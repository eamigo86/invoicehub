"""The draft invoice editor of the tenant UI: create, edit, line rows and the access rules."""

from datetime import date
from decimal import Decimal
from typing import Any

import pytest
from django.core.exceptions import ValidationError
from django.test import Client
from django.urls import reverse

from billing.models import Customer, Invoice, InvoiceLine, Product, TaxRate
from billing.services import InvalidTransition, draft_credit_note
from tenancy.context import tenant_context
from tenancy.models import Membership, Tenant
from tests.test_tenant_selection import text
from tests.test_web_customers import make_customer, viewer_signed_in
from tests.test_web_dashboard import owner_principal, signed_in
from tests.test_web_invoices import HTMX, UID, draft, issue

pytestmark = pytest.mark.django_db(transaction=True)

NEW = "/invoices/new/"
ADD = "/invoices/lines/add/"


def make_rate(tenant: Tenant, name: str = "Sales tax", rate_bp: int = 825) -> TaxRate:
    """Create a tax rate in a tenant.

    Args:
        tenant: Tenant that owns the rate.
        name: Name of the rate.
        rate_bp: Rate in basis points.

    Returns:
        The tax rate.
    """
    with tenant_context(tenant.pk):
        rate: TaxRate = TaxRate.objects.create(name=name, rate_bp=rate_bp)
    return rate


def make_product(tenant: Tenant, name: str = "Gadget") -> Product:
    """Create a product in a tenant.

    Args:
        tenant: Tenant that owns the product.
        name: Name of the product.

    Returns:
        The product.
    """
    with tenant_context(tenant.pk):
        product: Product = Product.objects.create(name=name, unit_price=250)
    return product


def member_id(tenant: Tenant) -> int:
    """Find the user who is the one member of a tenant.

    Args:
        tenant: Tenant with a single member.

    Returns:
        The primary key of the user.
    """
    return int(Membership.objects.filter(tenant=tenant).values_list("user_id", flat=True)[0])


def line(index: int, **values: Any) -> dict[str, Any]:
    """Build the posted fields of one line row.

    Args:
        index: Number of the row.
        **values: Field values by short name, such as description or price.

    Returns:
        The fields prefixed the way the form posts them, plus the row marker.
    """
    return {f"line-{index}-{name}": value for name, value in values.items()}


def payload(
    customer: Customer | int | str, /, *rows: dict[str, Any], **header: Any
) -> dict[str, Any]:
    """Build the posted data of the editor.

    Args:
        customer: Customer of the invoice, or an id.
        *rows: Fields of each row, as built by line.
        **header: Other header fields, which override the defaults.

    Returns:
        The posted data, with the row markers in order.
    """
    data: dict[str, Any] = {
        "customer": customer.pk if isinstance(customer, Customer) else customer,
        "currency": "USD",
        "due_date": "",
        "notes": "",
        "row": [str(index) for index in range(len(rows))],
        **header,
    }
    for row in rows:
        data.update(row)
    return data


def stored(tenant: Tenant) -> list[Invoice]:
    """List the invoices of a tenant.

    Args:
        tenant: Tenant to read.

    Returns:
        The invoices, oldest first.
    """
    with tenant_context(tenant.pk):
        return list(Invoice.objects.order_by("created_at"))


def lines_of(invoice: Invoice) -> list[InvoiceLine]:
    """List the stored lines of an invoice.

    Args:
        invoice: Invoice to read.

    Returns:
        The lines in position order.
    """
    with tenant_context(invoice.tenant_id):
        return list(invoice.lines.order_by("position"))


def test_the_urls_sit_under_invoices() -> None:
    """The editor routes have stable names and paths."""
    assert reverse("web:invoice_new") == NEW
    assert reverse("web:invoice_edit", args=[UID]) == f"/invoices/{UID}/edit/"
    assert reverse("web:invoice_line_add") == ADD


def test_the_new_form_is_a_page_with_a_blank_row(client: Client) -> None:
    """Without HTMX the form is a whole page with one empty row.

    Args:
        client: Django test client fixture.
    """
    tenant, _ = signed_in(client)
    make_customer(tenant, "Globex")
    body = text(client.get(NEW))
    assert "<html" in body
    assert "Globex" in body
    assert body.count('name="line-0-description"') == 1
    assert 'name="row" value="0"' in body


def test_the_new_form_is_a_fragment_for_htmx(client: Client) -> None:
    """With HTMX only the form comes back.

    Args:
        client: Django test client fixture.
    """
    signed_in(client)
    body = text(client.get(NEW, headers=HTMX))
    assert "<html" not in body
    assert 'id="invoice-editor"' in body


def test_creating_a_draft_stores_cents_basis_points_and_the_totals(client: Client) -> None:
    """A decimal price, a percent discount and a tax rate become cents and basis points.

    Args:
        client: Django test client fixture.
    """
    tenant, _ = signed_in(client)
    customer = make_customer(tenant)
    rate = make_rate(tenant)
    product = make_product(tenant)
    data = payload(
        customer,
        line(
            0,
            description="Consulting",
            product=product.pk,
            quantity="2.5",
            price="19.99",
            discount="10",
            tax_rates=[rate.pk],
        ),
        currency="CAD",
        due_date="2031-02-03",
        notes="Thanks",
    )
    response = client.post(NEW, data)
    (invoice,) = stored(tenant)
    assert response.status_code == 302
    assert response.headers["Location"] == reverse("web:invoice_detail", args=[invoice.pk])
    assert invoice.status == Invoice.Status.DRAFT
    assert (invoice.customer_id, invoice.currency, invoice.notes) == (customer.pk, "CAD", "Thanks")
    assert invoice.due_date == date(2031, 2, 3)
    (row,) = lines_of(invoice)
    assert (row.description, row.quantity, row.unit_price, row.discount_bp) == (
        "Consulting",
        Decimal("2.5"),
        1999,
        1000,
    )
    assert row.product_id == product.pk
    assert (row.net, row.total) == (4498, 4869)
    assert invoice.total == 4869


def test_saving_with_htmx_redirects_with_a_header(client: Client) -> None:
    """HTMX is told to navigate to the detail page instead of swapping it in.

    Args:
        client: Django test client fixture.
    """
    tenant, _ = signed_in(client)
    customer = make_customer(tenant)
    data = payload(customer, line(0, description="Item", quantity="1", price="1.00"))
    response = client.post(NEW, data, headers=HTMX)
    (invoice,) = stored(tenant)
    assert response.status_code == 200
    assert response.headers["HX-Redirect"] == reverse("web:invoice_detail", args=[invoice.pk])


def test_a_blank_row_is_ignored(client: Client) -> None:
    """A row nobody filled in is dropped, so a draft can have no lines yet.

    Args:
        client: Django test client fixture.
    """
    tenant, _ = signed_in(client)
    customer = make_customer(tenant)
    assert client.post(NEW, payload(customer, line(0, quantity="1"))).status_code == 302
    (invoice,) = stored(tenant)
    assert lines_of(invoice) == []


@pytest.mark.parametrize(
    "row",
    [
        {"description": "", "quantity": "1", "price": "5.00"},
        {"description": "x", "quantity": "1.2345", "price": "5.00"},
        {"description": "x", "quantity": "-1", "price": "5.00"},
        {"description": "x", "quantity": "1", "price": "5.999"},
        {"description": "x", "quantity": "1", "price": "-5"},
        {"description": "x", "quantity": "1", "price": "abc"},
        {"description": "x", "quantity": "1", "price": "5", "discount": "100.01"},
        {"description": "x", "quantity": "", "price": "5"},
    ],
)
def test_invalid_rows_give_inline_errors_and_store_nothing(
    client: Client, row: dict[str, str]
) -> None:
    """Bad quantities, prices and discounts answer 422 with the row's errors.

    Args:
        client: Django test client fixture.
        row: Posted fields of the bad row.
    """
    tenant, _ = signed_in(client)
    customer = make_customer(tenant)
    response = client.post(NEW, payload(customer, line(0, **row)), headers=HTMX)
    assert response.status_code == 422
    assert "text-red-700" in text(response)
    assert "<html" not in text(response)
    assert stored(tenant) == []


def test_a_missing_customer_is_an_error_without_htmx_too(client: Client) -> None:
    """The page is rendered again with status 422 and the typed lines kept.

    Args:
        client: Django test client fixture.
    """
    tenant, _ = signed_in(client)
    data = payload("", line(0, description="Keep me", quantity="1", price="1"))
    response = client.post(NEW, data)
    assert response.status_code == 422
    assert "<html" in text(response)
    assert 'value="Keep me"' in text(response)
    assert stored(tenant) == []


def test_the_edit_form_is_prefilled(client: Client) -> None:
    """The customer, due date, notes and the line values come from the stored draft.

    Args:
        client: Django test client fixture.
    """
    tenant, user = signed_in(client)
    invoice = draft(tenant, user.pk, make_customer(tenant, "Globex"))
    body = text(client.get(f"/invoices/{invoice.pk}/edit/"))
    assert 'value="Widget"' in body
    assert 'value="5.00"' in body
    assert "selected" in body and "Globex" in body


def test_editing_replaces_the_lines_and_the_header(client: Client) -> None:
    """Saving an edit changes the customer, currency and dates and replaces every line.

    Args:
        client: Django test client fixture.
    """
    tenant, user = signed_in(client)
    invoice = draft(tenant, user.pk, make_customer(tenant, "Globex"))
    other = make_customer(tenant, "Initech")
    data = payload(
        other,
        line(3, description="First", quantity="1", price="1.00"),
        currency="MXN",
        due_date="2031-05-06",
    )
    data["row"] = ["3"]
    response = client.post(f"/invoices/{invoice.pk}/edit/", data)
    assert response.status_code == 302
    (saved,) = stored(tenant)
    assert (saved.pk, saved.customer_id, saved.currency) == (invoice.pk, other.pk, "MXN")
    assert saved.due_date == date(2031, 5, 6)
    assert [row.description for row in lines_of(saved)] == ["First"]


def test_adding_a_line_returns_one_new_row_numbered_after_the_others(client: Client) -> None:
    """The add endpoint answers a single table row with the next free index.

    Args:
        client: Django test client fixture.
    """
    signed_in(client)
    response = client.post(ADD, {"row": ["0", "4"]}, headers=HTMX)
    body = text(response)
    assert response.status_code == 200
    assert body.count("<tr") == 1
    assert 'name="line-5-description"' in body
    assert 'name="row" value="5"' in body
    assert "<html" not in body
    assert client.get(ADD).status_code == 405


def test_adding_a_line_without_htmx_rerenders_the_form_and_stores_nothing(client: Client) -> None:
    """The add button works as a plain submit, keeping what was typed.

    Args:
        client: Django test client fixture.
    """
    tenant, _ = signed_in(client)
    customer = make_customer(tenant)
    data = payload(customer, line(0, description="Typed", quantity="1", price="2"), add_line="1")
    response = client.post(NEW, data)
    body = text(response)
    assert response.status_code == 200
    assert 'value="Typed"' in body
    assert 'name="line-1-description"' in body
    assert stored(tenant) == []


@pytest.mark.parametrize("headers", [{}, HTMX])
def test_removing_a_line_drops_only_that_row(client: Client, headers: dict[str, str]) -> None:
    """The remove button re-renders the form without the chosen row and saves nothing.

    Args:
        client: Django test client fixture.
        headers: Request headers, with and without HTMX.
    """
    tenant, _ = signed_in(client)
    customer = make_customer(tenant)
    rows = [line(i, description=f"Row {i}", quantity="1", price="1") for i in range(3)]
    data = payload(customer, *rows, remove_line="1")
    body = text(client.post(NEW, data, headers=headers))
    assert 'value="Row 0"' in body and 'value="Row 2"' in body
    assert "Row 1" not in body
    assert 'name="row" value="1"' not in body
    assert stored(tenant) == []


def test_a_foreign_or_unknown_draft_is_a_404(client: Client) -> None:
    """An id that matches no invoice of the tenant is not found.

    Args:
        client: Django test client fixture.
    """
    signed_in(client)
    assert client.get(f"/invoices/{UID}/edit/").status_code == 404
    assert client.post(f"/invoices/{UID}/edit/", {}).status_code == 404


def refuse_cases(tenant: Tenant, user_id: int) -> dict[str, Invoice]:
    """Create one issued invoice, one credit note draft and one voided invoice.

    Args:
        tenant: Tenant that owns them.
        user_id: Primary key of the acting user.

    Returns:
        The documents by what they are.
    """
    customer = make_customer(tenant)
    issued = issue(tenant, user_id, customer)
    voided = issue(tenant, user_id, customer, 700)
    with tenant_context(tenant.pk):
        Invoice.objects.filter(pk=voided.pk).update(status=Invoice.Status.VOIDED)
        note = draft_credit_note(owner_principal(tenant, user_id), issued)
    return {"issued": issued, "credit note": note, "voided": voided}


@pytest.mark.parametrize("headers", [{}, HTMX])
def test_only_a_draft_invoice_opens_in_the_editor(client: Client, headers: dict[str, str]) -> None:
    """An issued invoice, a credit note and a voided invoice go back to their detail page.

    Args:
        client: Django test client fixture.
        headers: Request headers, with and without HTMX.
    """
    tenant, user = signed_in(client)
    for name, invoice in refuse_cases(tenant, user.pk).items():
        detail = reverse("web:invoice_detail", args=[invoice.pk])
        url = f"/invoices/{invoice.pk}/edit/"
        for response in (client.get(url, headers=headers), client.post(url, {}, headers=headers)):
            if headers:
                assert response.headers["HX-Redirect"] == detail, name
            else:
                assert response.status_code == 302, name
                assert response.headers["Location"] == detail, name
        assert [row.pk for row in stored(tenant)].count(invoice.pk) == 1, name
        assert lines_of(invoice)[0].description == "Widget" or name == "credit note"


def test_a_viewer_cannot_open_or_use_the_editor(client: Client) -> None:
    """Every editor route is a 403 for a read-only member.

    Args:
        client: Django test client fixture.
    """
    tenant = viewer_signed_in(client)
    customer = make_customer(tenant)
    own = draft(tenant, member_id(tenant), customer)
    data = payload(customer, line(0, description="x", quantity="1", price="1"))
    for url in (NEW, f"/invoices/{own.pk}/edit/"):
        assert client.get(url).status_code == 403
        assert client.post(url, data).status_code == 403
    assert client.post(ADD, {"row": ["0"]}).status_code == 403
    assert len(stored(tenant)) == 1


def test_the_list_offers_new_draft_only_to_writers(client: Client) -> None:
    """The New draft button is on the list for an owner and missing for a viewer.

    Args:
        client: Django test client fixture.
    """
    signed_in(client)
    assert f'href="{NEW}"' in text(client.get("/invoices/"))
    viewer = Client()
    viewer_signed_in(viewer)
    assert NEW not in text(viewer.get("/invoices/"))


def test_the_detail_offers_edit_only_for_a_draft_and_a_writer(client: Client) -> None:
    """A draft shows Edit to a writer; an issued invoice and a viewer's page do not.

    Args:
        client: Django test client fixture.
    """
    tenant, user = signed_in(client)
    own = draft(tenant, user.pk, make_customer(tenant))
    sent = issue(tenant, user.pk, make_customer(tenant, "Other"))
    assert f"/invoices/{own.pk}/edit/" in text(client.get(f"/invoices/{own.pk}/"))
    assert "/edit/" not in text(client.get(f"/invoices/{sent.pk}/"))
    viewer = Client()
    viewer_tenant = viewer_signed_in(viewer)
    viewer_draft = draft(viewer_tenant, member_id(viewer_tenant), make_customer(viewer_tenant))
    assert "/edit/" not in text(viewer.get(f"/invoices/{viewer_draft.pk}/"))


def test_a_service_validation_error_is_shown_on_the_form(
    client: Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An error the service raises comes back on the form with a 422 and stores nothing.

    Args:
        client: Django test client fixture.
        monkeypatch: Pytest monkeypatch fixture, used to make the service refuse the draft.
    """
    tenant, _ = signed_in(client)

    def refuse(*args: Any) -> Invoice:
        raise ValidationError("The customer has no billing address.")

    monkeypatch.setattr("web.editor.save_draft", refuse)
    data = payload(make_customer(tenant), line(0, description="Item", quantity="1", price="1.00"))
    response = client.post(NEW, data)
    assert response.status_code == 422
    assert "The customer has no billing address." in text(response)
    assert stored(tenant) == []


def test_a_draft_issued_while_it_was_edited_is_refused_on_save(
    client: Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When the service finds the invoice is no longer a draft, the member goes to its page.

    Args:
        client: Django test client fixture.
        monkeypatch: Pytest monkeypatch fixture, used to issue the invoice behind the editor.
    """
    tenant, user = signed_in(client)
    invoice = draft(tenant, user.pk, make_customer(tenant))

    def issued_meanwhile(*args: Any) -> Invoice:
        raise InvalidTransition("Only a draft can be saved.")

    monkeypatch.setattr("web.editor.save_draft", issued_meanwhile)
    data = payload(invoice.customer_id, line(0, description="Item", quantity="1", price="1.00"))
    response = client.post(f"/invoices/{invoice.pk}/edit/", data)
    assert response.status_code == 302
    assert response.headers["Location"] == reverse("web:invoice_detail", args=[invoice.pk])
