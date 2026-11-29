"""The customer pages of the tenant UI: list, create, edit and delete with HTMX forms."""

from typing import Any

import pytest
from django.test import Client
from django.urls import reverse

from billing.models import Customer
from tenancy.context import tenant_context
from tenancy.models import Membership, Tenant
from tests.test_payments import issued_invoice
from tests.test_tenant_selection import join, make_user, text
from tests.test_web_dashboard import owner_principal, signed_in

pytestmark = pytest.mark.django_db(transaction=True)

HTMX = {"HX-Request": "true"}


def viewer_signed_in(client: Client) -> Tenant:
    """Sign in a read-only member of a company that is the active tenant.

    Args:
        client: Test client to sign in.

    Returns:
        The tenant.
    """
    user = make_user("vic")
    tenant = join(user, "Viewer Co", Membership.Role.VIEWER)
    client.force_login(user)
    client.post(f"/tenants/{tenant.pk}/select/")
    return tenant


def make_customer(tenant: Tenant, name: str = "Globex") -> Customer:
    """Create a customer in a tenant.

    Args:
        tenant: Tenant that owns the customer.
        name: Customer name.

    Returns:
        The customer.
    """
    with tenant_context(tenant.pk):
        customer: Customer = Customer.objects.create(name=name)
    return customer


def names(tenant: Tenant) -> list[str]:
    """List the customer names of a tenant.

    Args:
        tenant: Tenant to read.

    Returns:
        The names, sorted.
    """
    with tenant_context(tenant.pk):
        return sorted(Customer.objects.values_list("name", flat=True))


def test_the_urls_sit_under_customers() -> None:
    """The four customer routes have stable names and paths."""
    assert reverse("web:customers") == "/customers/"
    assert reverse("web:customer_new") == "/customers/new/"
    assert reverse("web:customer_edit", args=[7]) == "/customers/7/edit/"
    assert reverse("web:customer_delete", args=[7]) == "/customers/7/delete/"


def test_the_navigation_links_customers(client: Client) -> None:
    """Every page of the layout links to the customers page.

    Args:
        client: Django test client fixture.
    """
    signed_in(client)
    body = text(client.get("/"))
    assert 'href="/customers/"' in body


def test_the_layout_lets_htmx_swap_conflict_and_validation_responses(client: Client) -> None:
    """HTMX swaps 409 and 422 responses, which carry the messages, and not other errors.

    Args:
        client: Django test client fixture.
    """
    signed_in(client)
    body = text(client.get("/customers/"))
    assert 'name="htmx-config"' in body
    assert '"code": "409|422", "swap": true, "error": false' in body


def test_anonymous_visitors_are_sent_to_the_login(client: Client) -> None:
    """The list needs a signed-in user.

    Args:
        client: Django test client fixture.
    """
    response = client.get("/customers/")
    assert response.status_code == 302
    assert response.headers["Location"].startswith("/accounts/login/")


def test_the_list_shows_the_customers_with_their_controls(client: Client) -> None:
    """An owner sees every customer, a link to add one and edit and delete controls.

    Args:
        client: Django test client fixture.
    """
    tenant, _ = signed_in(client)
    customer = make_customer(tenant)
    body = text(client.get("/customers/"))
    assert "Globex" in body
    assert 'aria-current="page"' in body
    assert "/customers/new/" in body
    assert f"/customers/{customer.pk}/edit/" in body
    assert f"/customers/{customer.pk}/delete/" in body


def test_an_empty_list_says_so(client: Client) -> None:
    """Without customers the page explains it.

    Args:
        client: Django test client fixture.
    """
    signed_in(client)
    assert "No customers yet" in text(client.get("/customers/"))


def test_a_viewer_sees_the_list_without_edit_controls(client: Client) -> None:
    """A read-only member reads the rows but is offered nothing to change.

    Args:
        client: Django test client fixture.
    """
    tenant = viewer_signed_in(client)
    customer = make_customer(tenant)
    body = text(client.get("/customers/"))
    assert "Globex" in body
    assert "/customers/new/" not in body
    assert f"/customers/{customer.pk}/edit/" not in body
    assert f"/customers/{customer.pk}/delete/" not in body


def test_the_new_form_is_a_fragment_for_htmx(client: Client) -> None:
    """HTMX gets only the form, which posts back and swaps itself.

    Args:
        client: Django test client fixture.
    """
    signed_in(client)
    body = text(client.get("/customers/new/", headers=HTMX))
    assert "<html" not in body
    assert 'hx-post="/customers/new/"' in body
    assert 'name="name"' in body
    assert 'name="emails"' in body


def test_the_new_form_is_a_page_without_htmx(client: Client) -> None:
    """A plain request gets the whole page with the same form.

    Args:
        client: Django test client fixture.
    """
    signed_in(client)
    body = text(client.get("/customers/new/"))
    assert "<html" in body
    assert 'name="name"' in body


def test_creating_with_htmx_swaps_in_the_new_row(client: Client) -> None:
    """A valid post clears the form and refreshes the table out of band.

    Args:
        client: Django test client fixture.
    """
    tenant, _ = signed_in(client)
    response = client.post(
        "/customers/new/",
        {"name": "Initech", "emails": "a@example.com, b@example.com", "country": "US"},
        headers=HTMX,
    )
    body = text(response)
    assert response.status_code == 200
    assert "<html" not in body
    assert 'hx-swap-oob="true"' in body
    assert "Initech" in body
    assert names(tenant) == ["Initech"]
    with tenant_context(tenant.pk):
        assert Customer.objects.get().emails == ["a@example.com", "b@example.com"]


def test_creating_without_htmx_redirects_to_the_list(client: Client) -> None:
    """A plain post redirects and the list shows a confirmation.

    Args:
        client: Django test client fixture.
    """
    tenant, _ = signed_in(client)
    response = client.post("/customers/new/", {"name": "Initech", "country": "US"})
    assert response.status_code == 302
    assert response.headers["Location"] == "/customers/"
    assert names(tenant) == ["Initech"]
    assert "Initech was saved" in text(client.get("/customers/"))


def test_invalid_data_renders_inline_errors_and_stores_nothing(client: Client) -> None:
    """A blank name and a bad email come back in the form fragment with status 422.

    Args:
        client: Django test client fixture.
    """
    tenant, _ = signed_in(client)
    response = client.post(
        "/customers/new/", {"name": "", "emails": "nope", "country": "US"}, headers=HTMX
    )
    body = text(response)
    assert response.status_code == 422
    assert "<html" not in body
    assert "This field is required." in body
    assert "Enter a valid email address." in body
    assert names(tenant) == []


def test_invalid_data_without_htmx_rerenders_the_page(client: Client) -> None:
    """A plain invalid post gets the whole page back with the errors.

    Args:
        client: Django test client fixture.
    """
    signed_in(client)
    response = client.post("/customers/new/", {"name": "", "country": "US"})
    assert response.status_code == 422
    assert "<html" in text(response)
    assert "This field is required." in text(response)


def test_service_validation_errors_are_shown_on_the_form(
    client: Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A ValidationError raised by the service lands on its field, or on the form.

    Args:
        client: Django test client fixture.
        monkeypatch: Pytest monkeypatch fixture.
    """
    from django.core.exceptions import ValidationError

    from web import views

    def refuse(principal: Any, customer: Customer) -> Customer:
        raise ValidationError({"name": "Taken.", "tenant": "Odd."})

    signed_in(client)
    monkeypatch.setattr(views.CUSTOMERS, "save", refuse)
    response = client.post("/customers/new/", {"name": "X", "country": "US"}, headers=HTMX)
    assert response.status_code == 422
    assert "Taken." in text(response)
    assert "Odd." in text(response)


def test_the_edit_form_is_prefilled_and_saves_changes(client: Client) -> None:
    """Editing loads the row, and a post updates it in place.

    Args:
        client: Django test client fixture.
    """
    tenant, _ = signed_in(client)
    customer = make_customer(tenant)
    url = f"/customers/{customer.pk}/edit/"
    assert 'value="Globex"' in text(client.get(url, headers=HTMX))
    response = client.post(url, {"name": "Globex Corp", "country": "US"}, headers=HTMX)
    assert response.status_code == 200
    assert names(tenant) == ["Globex Corp"]


def test_an_unknown_customer_is_a_404(client: Client) -> None:
    """Editing or deleting an id that does not exist finds nothing.

    Args:
        client: Django test client fixture.
    """
    signed_in(client)
    assert client.get("/customers/999999/edit/").status_code == 404
    assert client.post("/customers/999999/delete/").status_code == 404


def test_deleting_with_htmx_returns_the_table(client: Client) -> None:
    """The delete post removes the row and answers with the refreshed table.

    Args:
        client: Django test client fixture.
    """
    tenant, _ = signed_in(client)
    customer = make_customer(tenant)
    response = client.post(f"/customers/{customer.pk}/delete/", headers=HTMX)
    assert response.status_code == 200
    assert "<html" not in text(response)
    assert "No customers yet" in text(response)
    assert names(tenant) == []


def test_deleting_without_htmx_redirects(client: Client) -> None:
    """A plain delete redirects to the list with a confirmation.

    Args:
        client: Django test client fixture.
    """
    tenant, _ = signed_in(client)
    customer = make_customer(tenant)
    response = client.post(f"/customers/{customer.pk}/delete/")
    assert response.status_code == 302
    assert response.headers["Location"] == "/customers/"
    assert "Globex was deleted" in text(client.get("/customers/"))


def test_a_customer_with_invoices_is_not_deleted(client: Client) -> None:
    """The protected relation refuses the delete, and the page says why.

    Args:
        client: Django test client fixture.
    """
    tenant, user = signed_in(client)
    with tenant_context(tenant.pk):
        customer = Customer.objects.create(name="Billed")
        issued_invoice(owner_principal(tenant, user.pk), customer, 1000)
    response = client.post(f"/customers/{customer.pk}/delete/", headers=HTMX)
    assert response.status_code == 409
    assert "has invoices and cannot be deleted" in text(response)
    assert names(tenant) == ["Billed"]


def test_deleting_needs_post(client: Client) -> None:
    """A GET never deletes.

    Args:
        client: Django test client fixture.
    """
    tenant, _ = signed_in(client)
    customer = make_customer(tenant)
    assert client.get(f"/customers/{customer.pk}/delete/").status_code == 405
    assert names(tenant) == ["Globex"]


def test_a_viewer_cannot_write(client: Client) -> None:
    """Every write path answers 403 for a read-only member, and nothing changes.

    Args:
        client: Django test client fixture.
    """
    tenant = viewer_signed_in(client)
    customer = make_customer(tenant)
    assert client.get("/customers/new/").status_code == 403
    assert client.post("/customers/new/", {"name": "X", "country": "US"}).status_code == 403
    edit = f"/customers/{customer.pk}/edit/"
    assert client.get(edit).status_code == 403
    assert client.post(edit, {"name": "Y", "country": "US"}).status_code == 403
    assert client.post(f"/customers/{customer.pk}/delete/").status_code == 403
    assert names(tenant) == ["Globex"]
