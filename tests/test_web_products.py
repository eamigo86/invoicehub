"""The product pages of the tenant UI: list, create, edit and delete, with the price in cents."""

import pytest
from django.test import Client
from django.urls import reverse

from billing.models import Customer, Invoice, InvoiceLine, Product
from core.models import Currency
from tenancy.context import tenant_context
from tenancy.models import Tenant
from tests.test_tenant_selection import text
from tests.test_web_customers import viewer_signed_in
from tests.test_web_dashboard import signed_in

pytestmark = pytest.mark.django_db(transaction=True)

HTMX = {"HX-Request": "true"}


def make_product(tenant: Tenant, name: str = "Widget", cents: int = 1999) -> Product:
    """Create a product in a tenant.

    Args:
        tenant: Tenant that owns the product.
        name: Product name.
        cents: Unit price in cents.

    Returns:
        The product.
    """
    with tenant_context(tenant.pk):
        product: Product = Product.objects.create(name=name, unit_price=cents)
    return product


def prices(tenant: Tenant) -> list[int]:
    """List the unit prices of a tenant, in cents.

    Args:
        tenant: Tenant to read.

    Returns:
        The prices, sorted.
    """
    with tenant_context(tenant.pk):
        return sorted(Product.objects.values_list("unit_price", flat=True))


def test_the_urls_sit_under_products() -> None:
    """The four product routes have stable names and paths."""
    assert reverse("web:products") == "/products/"
    assert reverse("web:product_new") == "/products/new/"
    assert reverse("web:product_edit", args=[7]) == "/products/7/edit/"
    assert reverse("web:product_delete", args=[7]) == "/products/7/delete/"


def test_the_navigation_links_products(client: Client) -> None:
    """Every page of the layout links to the products page, marked current on it.

    Args:
        client: Django test client fixture.
    """
    signed_in(client)
    assert 'href="/products/"' in text(client.get("/"))
    assert 'aria-current="page"' in text(client.get("/products/"))


def test_the_list_shows_prices_in_the_tenant_currency(client: Client) -> None:
    """The price column formats cents with the default currency of the tenant.

    Args:
        client: Django test client fixture.
    """
    tenant, _ = signed_in(client)
    tenant.default_currency = Currency.CAD
    tenant.save()
    product = make_product(tenant)
    body = text(client.get("/products/"))
    assert "Widget" in body
    assert "19.99 CAD" in body
    assert f"/products/{product.pk}/edit/" in body
    assert f"/products/{product.pk}/delete/" in body
    assert "/products/new/" in body


def test_an_empty_list_says_so(client: Client) -> None:
    """Without products the page explains it.

    Args:
        client: Django test client fixture.
    """
    signed_in(client)
    assert "No products yet" in text(client.get("/products/"))


def test_a_viewer_sees_the_list_without_edit_controls(client: Client) -> None:
    """A read-only member reads the rows but is offered nothing to change.

    Args:
        client: Django test client fixture.
    """
    tenant = viewer_signed_in(client)
    product = make_product(tenant)
    body = text(client.get("/products/"))
    assert "Widget" in body
    assert "/products/new/" not in body
    assert f"/products/{product.pk}/edit/" not in body


def test_the_new_form_asks_for_a_decimal_price(client: Client) -> None:
    """The form has a price field in decimal units and no cents field.

    Args:
        client: Django test client fixture.
    """
    signed_in(client)
    body = text(client.get("/products/new/", headers=HTMX))
    assert "<html" not in body
    assert 'hx-post="/products/new/"' in body
    assert 'name="price"' in body
    assert 'name="unit_price"' not in body


@pytest.mark.parametrize(
    ("typed", "cents"),
    [("19.99", 1999), ("10", 1000), ("0.1", 10), ("0", 0), ("1234567.89", 123456789)],
)
def test_the_price_becomes_integer_cents(client: Client, typed: str, cents: int) -> None:
    """A decimal price is stored exactly as integer cents.

    Args:
        client: Django test client fixture.
        typed: Price as typed.
        cents: Expected stored amount.
    """
    tenant, _ = signed_in(client)
    response = client.post("/products/new/", {"name": "Widget", "price": typed}, headers=HTMX)
    assert response.status_code == 200
    assert 'hx-swap-oob="true"' in text(response)
    assert prices(tenant) == [cents]


@pytest.mark.parametrize("typed", ["", "abc", "-1", "1.999", "NaN", "Infinity"])
def test_a_bad_price_is_refused_inline(client: Client, typed: str) -> None:
    """A missing, malformed, negative or sub-cent price is not stored.

    Args:
        client: Django test client fixture.
        typed: Price as typed.
    """
    tenant, _ = signed_in(client)
    response = client.post("/products/new/", {"name": "Widget", "price": typed}, headers=HTMX)
    assert response.status_code == 422
    assert 'id="id_price_error"' in text(response)
    assert prices(tenant) == []


def test_creating_without_htmx_redirects_to_the_list(client: Client) -> None:
    """A plain post redirects and the list confirms it.

    Args:
        client: Django test client fixture.
    """
    tenant, _ = signed_in(client)
    response = client.post("/products/new/", {"name": "Widget", "price": "5"})
    assert response.status_code == 302
    assert response.headers["Location"] == "/products/"
    assert prices(tenant) == [500]
    assert "Widget was saved" in text(client.get("/products/"))


def test_the_edit_form_shows_the_price_in_decimals_and_saves(client: Client) -> None:
    """Editing prefills 19.99 from 1999 cents and a post stores the new price.

    Args:
        client: Django test client fixture.
    """
    tenant, _ = signed_in(client)
    product = make_product(tenant)
    url = f"/products/{product.pk}/edit/"
    assert 'value="19.99"' in text(client.get(url, headers=HTMX))
    response = client.post(url, {"name": "Widget XL", "price": "25.50"}, headers=HTMX)
    assert response.status_code == 200
    with tenant_context(tenant.pk):
        product.refresh_from_db()
    assert (product.name, product.unit_price) == ("Widget XL", 2550)


def test_deleting_removes_the_product(client: Client) -> None:
    """The delete post answers with the refreshed table, or redirects without HTMX.

    Args:
        client: Django test client fixture.
    """
    tenant, _ = signed_in(client)
    first = make_product(tenant, "A")
    second = make_product(tenant, "B")
    response = client.post(f"/products/{first.pk}/delete/", headers=HTMX)
    assert response.status_code == 200
    assert "<html" not in text(response)
    assert client.post(f"/products/{second.pk}/delete/").status_code == 302
    assert prices(tenant) == []


def test_a_product_on_an_invoice_line_is_not_deleted(client: Client) -> None:
    """The protected relation refuses the delete, and the page says why.

    Args:
        client: Django test client fixture.
    """
    tenant, _ = signed_in(client)
    product = make_product(tenant)
    with tenant_context(tenant.pk):
        invoice = Invoice.objects.create(
            customer=Customer.objects.create(name="C"), currency=Currency.USD
        )
        InvoiceLine.objects.create(
            invoice=invoice, position=1, description="x", quantity=1, unit_price=1, product=product
        )
    response = client.post(f"/products/{product.pk}/delete/", headers=HTMX)
    assert response.status_code == 409
    assert "is used on invoice lines and cannot be deleted" in text(response)
    assert prices(tenant) == [1999]


def test_a_viewer_cannot_write(client: Client) -> None:
    """Every write path answers 403 for a read-only member, and nothing changes.

    Args:
        client: Django test client fixture.
    """
    tenant = viewer_signed_in(client)
    product = make_product(tenant)
    data = {"name": "Y", "price": "1"}
    assert client.get("/products/new/").status_code == 403
    assert client.post("/products/new/", data).status_code == 403
    assert client.post(f"/products/{product.pk}/edit/", data).status_code == 403
    assert client.post(f"/products/{product.pk}/delete/").status_code == 403
    assert prices(tenant) == [1999]
