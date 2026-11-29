"""The draft invoice editor of the tenant UI: create, edit, line rows and the access rules."""

import re
from datetime import date
from decimal import Decimal
from html.parser import HTMLParser
from typing import Any

import pytest
from django.core.exceptions import ValidationError
from django.test import Client
from django.urls import reverse

from billing.models import Customer, Invoice, InvoiceLine, Product, TaxRate
from billing.services import DraftLine, InvalidTransition, draft_credit_note, save_draft
from core.models import Currency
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


def test_the_edit_form_shows_stored_quantities_without_trailing_zeros(client: Client) -> None:
    """A stored 2 shows as 2, 10 as 10 and 1.5 as 1.5.

    Args:
        client: Django test client fixture.
    """
    tenant, user = signed_in(client)
    customer = make_customer(tenant, "Globex")
    with tenant_context(tenant.pk):
        invoice = save_draft(
            owner_principal(tenant, user.pk),
            Invoice(customer=customer, currency=Currency.USD),
            [
                DraftLine("A", Decimal(2), 100),
                DraftLine("B", Decimal(10), 100),
                DraftLine("C", Decimal("1.5"), 100),
            ],
        )
    body = text(client.get(f"/invoices/{invoice.pk}/edit/"))
    shown = re.findall(r'name="line-\d+-quantity"[^>]*value="([^"]*)"', body)
    assert shown == ["2", "10", "1.5"]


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


TOTALS = "/invoices/totals/"


def priced_rows(rate: TaxRate) -> list[dict[str, Any]]:
    """Build two rows whose amounts exercise quantity decimals, a discount and a tax rate.

    Args:
        rate: Tax rate applied to the first row.

    Returns:
        The posted fields of the rows.
    """
    return [
        line(
            0,
            description="Consulting",
            quantity="2.5",
            price="19.99",
            discount="10",
            tax_rates=[rate.pk],
        ),
        line(1, description="Setup", quantity="1", price="0.01"),
    ]


def test_the_totals_and_delete_urls_have_names() -> None:
    """The totals and delete routes have stable names and paths."""
    assert reverse("web:invoice_totals") == TOTALS
    assert reverse("web:invoice_delete", args=[UID]) == f"/invoices/{UID}/delete/"


def test_the_totals_fragment_shows_the_subtotal_tax_breakdown_and_total(client: Client) -> None:
    """The fragment is built from the posted rows, with the tax grouped by rate.

    Args:
        client: Django test client fixture.
    """
    tenant, _ = signed_in(client)
    customer = make_customer(tenant)
    rate = make_rate(tenant)
    response = client.post(TOTALS, payload(customer, *priced_rows(rate)), headers=HTMX)
    body = text(response)
    assert response.status_code == 200
    assert 'id="invoice-totals"' in body
    assert "<html" not in body
    assert "44.99 USD" in body
    assert "Sales tax (8.25%)" in body
    assert "3.71 USD" in body
    assert "48.70 USD" in body


def test_the_totals_fragment_agrees_with_the_saved_draft(client: Client) -> None:
    """What the page showed while typing is what the stored draft holds after saving.

    Args:
        client: Django test client fixture.
    """
    tenant, _ = signed_in(client)
    customer = make_customer(tenant)
    data = payload(customer, *priced_rows(make_rate(tenant)))
    shown = text(client.post(TOTALS, data, headers=HTMX))
    client.post(NEW, data)
    (invoice,) = stored(tenant)
    units, cents = divmod(invoice.total, 100)
    assert f"{units}.{cents:02d} USD" in shown
    assert (invoice.subtotal, invoice.tax_total) == (4499, 371)


def test_the_totals_use_the_company_currency_when_none_is_chosen(client: Client) -> None:
    """A blank currency shows the default currency of the active tenant.

    Args:
        client: Django test client fixture.
    """
    tenant, _ = signed_in(client)
    Tenant.objects.filter(pk=tenant.pk).update(default_currency="CAD")
    data = payload("", line(0, description="x", quantity="1", price="2"), currency="")
    assert "2.00 CAD" in text(client.post(TOTALS, data, headers=HTMX))


def test_totals_wait_for_valid_rows(client: Client) -> None:
    """A half-typed price gives a hint instead of an error status.

    Args:
        client: Django test client fixture.
    """
    signed_in(client)
    data = payload("", line(0, description="x", quantity="1", price="12."), currency="USD")
    data.update(line(0, price="abc"))
    response = client.post(TOTALS, data, headers=HTMX)
    assert response.status_code == 200
    assert "Totals appear once every line is valid" in text(response)


def test_no_rows_total_zero(client: Client) -> None:
    """An empty editor shows zero amounts.

    Args:
        client: Django test client fixture.
    """
    signed_in(client)
    assert "0.00 USD" in text(client.post(TOTALS, payload(""), headers=HTMX))


def test_totals_only_accept_post(client: Client) -> None:
    """The totals endpoint is not a page.

    Args:
        client: Django test client fixture.
    """
    signed_in(client)
    assert client.get(TOTALS).status_code == 405


def test_the_editor_recalculates_the_totals_when_typing_with_a_debounce(client: Client) -> None:
    """The totals block posts the form to the totals URL after the user stops typing.

    Args:
        client: Django test client fixture.
    """
    signed_in(client)
    body = text(client.get(NEW))
    assert f'hx-post="{TOTALS}"' in body
    assert 'hx-trigger="input delay:300ms from:#invoice-editor"' in body


def test_the_edit_page_and_a_failed_save_show_the_totals(client: Client) -> None:
    """The totals are rendered with the page, from the stored draft or from the typed rows.

    Args:
        client: Django test client fixture.
    """
    tenant, user = signed_in(client)
    customer = make_customer(tenant)
    invoice = draft(tenant, user.pk, customer)
    assert "5.00 USD" in text(client.get(f"/invoices/{invoice.pk}/edit/"))
    rows = [line(0, description="Typed", quantity="3", price="2.00"), line(1, description="")]
    rows[1].update(line(1, quantity="1", price="1"))
    response = client.post(NEW, payload(customer, *rows))
    assert response.status_code == 422
    assert "Totals appear once every line is valid" in text(response)


def test_a_viewer_cannot_compute_totals(client: Client) -> None:
    """The totals endpoint is a 403 for a read-only member.

    Args:
        client: Django test client fixture.
    """
    viewer_signed_in(client)
    assert client.post(TOTALS, payload("")).status_code == 403


def test_deleting_a_draft_removes_it_and_goes_to_the_list(client: Client) -> None:
    """A plain POST deletes the draft with its lines and redirects to the list.

    Args:
        client: Django test client fixture.
    """
    tenant, user = signed_in(client)
    invoice = draft(tenant, user.pk, make_customer(tenant))
    response = client.post(f"/invoices/{invoice.pk}/delete/")
    assert response.status_code == 302
    assert response.headers["Location"] == reverse("web:invoices")
    assert stored(tenant) == []
    with tenant_context(tenant.pk):
        assert InvoiceLine.objects.count() == 0


def test_deleting_with_htmx_sends_a_redirect_header(client: Client) -> None:
    """HTMX is told to go to the list.

    Args:
        client: Django test client fixture.
    """
    tenant, user = signed_in(client)
    invoice = draft(tenant, user.pk, make_customer(tenant))
    response = client.post(f"/invoices/{invoice.pk}/delete/", headers=HTMX)
    assert response.headers["HX-Redirect"] == reverse("web:invoices")
    assert stored(tenant) == []


def test_only_a_draft_invoice_is_deleted(client: Client) -> None:
    """Issued invoices, credit notes and voided invoices are kept and the member is sent back.

    Args:
        client: Django test client fixture.
    """
    tenant, user = signed_in(client)
    cases = refuse_cases(tenant, user.pk)
    for name, invoice in cases.items():
        response = client.post(f"/invoices/{invoice.pk}/delete/")
        detail = reverse("web:invoice_detail", args=[invoice.pk])
        assert response.headers["Location"] == detail, name
    assert len(stored(tenant)) == 3


def test_deleting_needs_post_and_a_known_draft(client: Client) -> None:
    """GET is refused and an unknown id is a 404.

    Args:
        client: Django test client fixture.
    """
    tenant, user = signed_in(client)
    invoice = draft(tenant, user.pk, make_customer(tenant))
    assert client.get(f"/invoices/{invoice.pk}/delete/").status_code == 405
    assert client.post(f"/invoices/{UID}/delete/").status_code == 404
    assert len(stored(tenant)) == 1


def test_a_viewer_cannot_delete_a_draft(client: Client) -> None:
    """Deleting is a 403 for a read-only member and the draft stays.

    Args:
        client: Django test client fixture.
    """
    tenant = viewer_signed_in(client)
    invoice = draft(tenant, member_id(tenant), make_customer(tenant))
    assert client.post(f"/invoices/{invoice.pk}/delete/").status_code == 403
    assert len(stored(tenant)) == 1


def test_the_detail_offers_delete_only_for_a_draft_and_a_writer(client: Client) -> None:
    """A draft shows a Delete button to a writer; an issued invoice and a viewer see none.

    Args:
        client: Django test client fixture.
    """
    tenant, user = signed_in(client)
    own = draft(tenant, user.pk, make_customer(tenant))
    sent = issue(tenant, user.pk, make_customer(tenant, "Other"))
    assert f"/invoices/{own.pk}/delete/" in text(client.get(f"/invoices/{own.pk}/"))
    assert "/delete/" not in text(client.get(f"/invoices/{sent.pk}/"))
    viewer = Client()
    viewer_tenant = viewer_signed_in(viewer)
    theirs = draft(viewer_tenant, member_id(viewer_tenant), make_customer(viewer_tenant))
    assert "/delete/" not in text(viewer.get(f"/invoices/{theirs.pk}/"))


def test_totals_wait_when_the_service_refuses_the_rows(
    client: Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Rows the service finds out of range give the same hint as half-typed ones, not an error.

    Args:
        client: Django test client fixture.
        monkeypatch: Pytest monkeypatch fixture, used to make the service refuse the rows.
    """
    tenant, _ = signed_in(client)

    def refuse(*args: Any) -> None:
        raise ValidationError("A line amount is out of range.")

    monkeypatch.setattr("web.editor.draft_totals", refuse)
    data = payload(make_customer(tenant), *priced_rows(make_rate(tenant)))
    response = client.post(TOTALS, data, headers=HTMX)
    assert response.status_code == 200
    assert "Totals appear once every line is valid" in text(response)


def test_a_draft_issued_before_the_delete_is_kept(
    client: Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When the service finds the invoice is no longer a draft, nothing is deleted.

    Args:
        client: Django test client fixture.
        monkeypatch: Pytest monkeypatch fixture, used to issue the invoice behind the page.
    """
    tenant, user = signed_in(client)
    invoice = draft(tenant, user.pk, make_customer(tenant))

    def issued_meanwhile(*args: Any) -> None:
        raise InvalidTransition("Only a draft can be deleted.")

    monkeypatch.setattr("web.editor.delete_draft", issued_meanwhile)
    response = client.post(f"/invoices/{invoice.pk}/delete/")
    assert response.status_code == 302
    assert response.headers["Location"] == reverse("web:invoice_detail", args=[invoice.pk])
    assert [row.pk for row in stored(tenant)] == [invoice.pk]


class NestedHtmxFinder(HTMLParser):
    """Collect the htmx elements that inherit a target declared as this by an ancestor."""

    def __init__(self) -> None:
        """Start with no open elements and nothing found."""
        super().__init__()
        self.open: list[tuple[str, bool]] = []
        self.inheriting: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """Track the open elements and record a request element that inherits this.

        Args:
            tag: Name of the element.
            attrs: Attributes of the element.
        """
        found = dict(attrs)
        own = "hx-target" in found
        asks = "hx-get" in found or "hx-post" in found
        if asks and not own and any(declares for _, declares in self.open):
            self.inheriting.append(found.get("id") or tag)
        if tag not in {"input", "br", "img", "meta", "link", "hr"}:
            self.open.append((tag, found.get("hx-target") == "this"))

    def handle_endtag(self, tag: str) -> None:
        """Close the innermost open element of the same name.

        Args:
            tag: Name of the element.
        """
        for index in range(len(self.open) - 1, -1, -1):
            if self.open[index][0] == tag:
                del self.open[index:]
                return


def test_no_htmx_element_inherits_a_target_of_this(client: Client) -> None:
    """Inside an element whose target is this, a request element names its own target.

    An inherited target of this resolves to the ancestor, so the response would replace the
    whole editor instead of the element that asked.

    Args:
        client: Django test client fixture.
    """
    signed_in(client)
    finder = NestedHtmxFinder()
    finder.feed(text(client.get(NEW)))
    assert finder.inheriting == []


def test_the_totals_fragment_keeps_its_own_target(client: Client) -> None:
    """The fragment that replaces the totals section still targets itself.

    Args:
        client: Django test client fixture.
    """
    signed_in(client)
    body = text(client.post(TOTALS, payload("", line(0)), headers=HTMX))
    assert 'id="invoice-totals"' in body
    assert 'hx-target="this"' in body
