"""The invoice pages of the tenant UI: the list with filters and pagination."""

from datetime import date, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from billing.models import Customer, Invoice, TaxRate
from billing.services import DraftLine, draft_credit_note, issue_invoice, save_draft
from billing.tasks import render_invoice_pdf
from core.models import Currency
from tenancy.context import tenant_context
from tenancy.models import Tenant
from tests.test_payments import issued_invoice, pay
from tests.test_tenant_selection import make_user, text
from tests.test_web_customers import make_customer, viewer_signed_in
from tests.test_web_dashboard import owner_principal, signed_in

pytestmark = pytest.mark.django_db(transaction=True)

HTMX = {"HX-Request": "true"}
UID = "6f1d1a2e-0000-4000-8000-000000000001"


def issue(
    tenant: Tenant,
    user_id: int,
    customer: Customer,
    cents: int = 1000,
    due: date | None = None,
) -> Invoice:
    """Draft and issue an invoice in a tenant.

    Args:
        tenant: Tenant that owns the invoice.
        user_id: Primary key of the acting user.
        customer: Customer to invoice.
        cents: Price of the single line, which is also the total.
        due: Due date, or None for the default.

    Returns:
        The issued invoice.
    """
    with tenant_context(tenant.pk):
        writer = owner_principal(tenant, user_id)
        draft = save_draft(
            writer,
            Invoice(customer=customer, currency=Currency.USD, due_date=due),
            [DraftLine("Widget", Decimal(1), cents)],
        )
        return issue_invoice(writer, draft)


def draft(tenant: Tenant, user_id: int, customer: Customer) -> Invoice:
    """Save a draft invoice in a tenant.

    Args:
        tenant: Tenant that owns the invoice.
        user_id: Primary key of the acting user.
        customer: Customer to invoice.

    Returns:
        The draft.
    """
    with tenant_context(tenant.pk):
        return save_draft(
            owner_principal(tenant, user_id),
            Invoice(customer=customer, currency=Currency.USD),
            [DraftLine("Widget", Decimal(1), 500)],
        )


def table(client: Client, query: dict[str, str | int] | None = None) -> str:
    """Fetch the table fragment, which leaves out the filter form and its customer options.

    Args:
        client: Test client to ask with.
        query: Query string of the request.

    Returns:
        The fragment as text.
    """
    return text(client.get("/invoices/", query or {}, headers=HTMX))


def test_the_url_sits_under_invoices() -> None:
    """The list route has a stable name and path."""
    assert reverse("web:invoices") == "/invoices/"
    assert reverse("web:invoice_detail", args=[UID]) == f"/invoices/{UID}/"
    assert reverse("web:invoice_pdf", args=[UID]) == f"/invoices/{UID}/pdf/"


def test_the_navigation_links_invoices(client: Client) -> None:
    """Every page of the layout links to the invoices page, marked current on it.

    Args:
        client: Django test client fixture.
    """
    signed_in(client)
    assert 'href="/invoices/"' in text(client.get("/"))
    assert 'aria-current="page"' in text(client.get("/invoices/"))


def test_the_list_shows_number_customer_dates_amounts_and_status(client: Client) -> None:
    """A row shows the reference, customer, dates, total, balance due and status.

    Args:
        client: Django test client fixture.
    """
    tenant, user = signed_in(client)
    due = date.today() + timedelta(days=30)
    invoice = issue(tenant, user.pk, make_customer(tenant, "Globex"), 123456, due)
    body = text(client.get("/invoices/"))
    assert invoice.reference in body
    assert "Globex" in body
    assert "1,234.56 USD" in body
    assert due.strftime("%b") in body
    assert "Issued" in body


def test_a_draft_has_a_label_and_no_balance(client: Client) -> None:
    """A draft has no number yet, so the row says Draft and shows no balance due.

    Args:
        client: Django test client fixture.
    """
    tenant, user = signed_in(client)
    draft(tenant, user.pk, make_customer(tenant))
    body = text(client.get("/invoices/"))
    assert "Draft" in body
    assert "5.00 USD" in body
    assert body.count("5.00 USD") == 1


def test_the_balance_due_counts_payments(client: Client) -> None:
    """The balance column is the total minus what the payments settled.

    Args:
        client: Django test client fixture.
    """
    tenant, user = signed_in(client)
    with tenant_context(tenant.pk):
        writer = owner_principal(tenant, user.pk)
        invoice = issued_invoice(writer, Customer.objects.create(name="Paid Co"), 1000)
        pay(writer, [(invoice, 400)])
    body = text(client.get("/invoices/"))
    assert "10.00 USD" in body
    assert "6.00 USD" in body


def test_the_empty_list_says_so(client: Client) -> None:
    """With no invoices the page shows an empty message instead of a table.

    Args:
        client: Django test client fixture.
    """
    signed_in(client)
    assert "No invoices found" in text(client.get("/invoices/"))


def test_a_viewer_can_list(client: Client) -> None:
    """Every role holds invoices:read, so a viewer opens the list.

    Args:
        client: Django test client fixture.
    """
    viewer_signed_in(client)
    assert client.get("/invoices/").status_code == 200


def test_the_status_filter(client: Client) -> None:
    """Only the invoices in the chosen status are listed.

    Args:
        client: Django test client fixture.
    """
    tenant, user = signed_in(client)
    issue(tenant, user.pk, make_customer(tenant, "Issued Co"))
    draft(tenant, user.pk, make_customer(tenant, "Draft Co"))
    body = table(client, {"status": "draft"})
    assert "Draft Co" in body
    assert "Issued Co" not in body


def test_the_kind_filter(client: Client) -> None:
    """Credit notes can be told apart from invoices.

    Args:
        client: Django test client fixture.
    """
    tenant, user = signed_in(client)
    original = issue(tenant, user.pk, make_customer(tenant, "Credited Co"))
    other = issue(tenant, user.pk, make_customer(tenant, "Plain Co"))
    with tenant_context(tenant.pk):
        note = draft_credit_note(owner_principal(tenant, user.pk), original)
    notes = table(client, {"kind": "credit_note"})
    assert notes.count("<tr") == 2
    assert "Credit note" in notes
    assert note.kind == Invoice.Kind.CREDIT_NOTE
    assert "Plain Co" not in notes
    invoices = table(client, {"kind": "invoice"})
    assert other.reference in invoices
    assert invoices.count("<tr") == 3


def test_the_filters_start_on_an_all_option(client: Client) -> None:
    """The status and kind selects open on a blank option, so they filter nothing by default.

    Args:
        client: Django test client fixture.
    """
    signed_in(client)
    body = text(client.get("/invoices/"))
    for name, label in (("status", "All statuses"), ("kind", "All kinds")):
        select = body.split(f'name="{name}"', 1)[1].split("</select>", 1)[0]
        first = select.split("</option>", 1)[0]
        assert 'value=""' in first
        assert "selected" in first
        assert label in first


def test_an_untouched_filter_form_lists_every_status(client: Client) -> None:
    """What the form sends with nothing chosen lists drafts and issued invoices alike.

    Args:
        client: Django test client fixture.
    """
    tenant, user = signed_in(client)
    issue(tenant, user.pk, make_customer(tenant, "Issued Co"))
    draft(tenant, user.pk, make_customer(tenant, "Draft Co"))
    empty: dict[str, str | int] = {
        "status": "",
        "kind": "",
        "customer": "",
        "issued_from": "",
        "issued_to": "",
    }
    body = table(client, empty)
    assert "Draft Co" in body
    assert "Issued Co" in body


def test_the_customer_filter(client: Client) -> None:
    """Only the invoices of the chosen customer are listed.

    Args:
        client: Django test client fixture.
    """
    tenant, user = signed_in(client)
    wanted = make_customer(tenant, "Wanted Co")
    issue(tenant, user.pk, wanted)
    issue(tenant, user.pk, make_customer(tenant, "Other Co"))
    body = table(client, {"customer": wanted.pk})
    assert "Wanted Co" in body
    assert "Other Co" not in body


def test_the_date_range_filters(client: Client) -> None:
    """The issue and due date ranges include both ends.

    Args:
        client: Django test client fixture.
    """
    tenant, user = signed_in(client)
    # The issue date is the tenant's calendar day, which differs from the host's in the evening.
    today = timezone.localdate(timezone=ZoneInfo(tenant.timezone))
    day = timedelta(days=1)
    soon = issue(tenant, user.pk, make_customer(tenant, "Soon Co"), due=today + 5 * day)
    later = issue(tenant, user.pk, make_customer(tenant, "Later Co"), due=today + 60 * day)
    both = table(client, {"issued_from": str(today), "issued_to": str(today)})
    assert soon.reference in both and later.reference in both
    assert "No invoices found" in table(client, {"issued_from": str(today + day)})
    assert "No invoices found" in table(client, {"issued_to": str(today - day)})
    due = table(client, {"due_from": str(today), "due_to": str(today + 5 * day)})
    assert soon.reference in due
    assert later.reference not in due
    only_late = table(client, {"due_from": str(today + 6 * day)})
    assert later.reference in only_late and soon.reference not in only_late


def test_a_bad_filter_value_is_a_422_with_a_message(client: Client) -> None:
    """An unknown status or a malformed date lists nothing and says what is wrong.

    Args:
        client: Django test client fixture.
    """
    tenant, user = signed_in(client)
    issue(tenant, user.pk, make_customer(tenant, "Hidden Co"))
    for query in ({"status": "bogus"}, {"issued_from": "not-a-date"}, {"customer": "999999"}):
        response = client.get("/invoices/", query)
        assert response.status_code == 422, query
        assert "<table" not in text(response)
        assert "Check the filters" in text(response)


def test_the_list_is_paginated_by_fifty(client: Client) -> None:
    """The first page holds 50 rows, the second the rest, and page links keep the filters.

    Args:
        client: Django test client fixture.
    """
    tenant, user = signed_in(client)
    customer = make_customer(tenant)
    for _ in range(51):
        draft(tenant, user.pk, customer)
    first = text(client.get("/invoices/", {"status": "draft"}))
    assert first.count("<tr") == 51
    assert "Page 1 of 2" in first
    assert "status=draft" in first and "page=2" in first
    second = text(client.get("/invoices/", {"status": "draft", "page": "2"}))
    assert second.count("<tr") == 2
    assert "Page 2 of 2" in second


def test_an_out_of_range_page_shows_the_last_one(client: Client) -> None:
    """A page number past the end, or not a number, never crashes.

    Args:
        client: Django test client fixture.
    """
    tenant, user = signed_in(client)
    draft(tenant, user.pk, make_customer(tenant))
    assert "Page 1 of 1" in text(client.get("/invoices/", {"page": 99}))
    assert "Page 1 of 1" in text(client.get("/invoices/", {"page": "x"}))


def test_htmx_gets_the_table_fragment_that_pushes_the_url(client: Client) -> None:
    """An HTMX request gets only the table, and the filter form pushes the URL.

    Args:
        client: Django test client fixture.
    """
    tenant, user = signed_in(client)
    issue(tenant, user.pk, make_customer(tenant, "Frag Co"))
    fragment = text(client.get("/invoices/", {"status": "issued"}, headers=HTMX))
    assert "Frag Co" in fragment
    assert "<html" not in fragment
    page = text(client.get("/invoices/"))
    assert 'hx-get="/invoices/"' in page
    assert 'hx-push-url="true"' in page
    assert 'hx-target="#invoice-table"' in page


def detail(client: Client, invoice: Invoice) -> str:
    """Fetch the detail page of an invoice.

    Args:
        client: Test client to ask with.
        invoice: Invoice to open.

    Returns:
        The page as text.
    """
    response = client.get(f"/invoices/{invoice.pk}/")
    assert response.status_code == 200
    return text(response)


def test_the_list_links_each_row_to_its_detail(client: Client) -> None:
    """The number or draft label of a row opens the invoice.

    Args:
        client: Django test client fixture.
    """
    tenant, user = signed_in(client)
    invoice = issue(tenant, user.pk, make_customer(tenant))
    assert f'href="/invoices/{invoice.pk}/"' in table(client)


def test_the_detail_shows_header_customer_lines_and_totals(client: Client) -> None:
    """The page holds the header, the frozen customer, the lines and the totals.

    Args:
        client: Django test client fixture.
    """
    tenant, user = signed_in(client)
    with tenant_context(tenant.pk):
        customer = Customer.objects.create(name="Globex", city="Springfield", emails=["a@x.io"])
        rate = TaxRate.objects.create(name="Sales", rate_bp=825)
        writer = owner_principal(tenant, user.pk)
        draft_row = save_draft(
            writer,
            Invoice(customer=customer, currency=Currency.USD, notes="Thanks!"),
            [DraftLine("Consulting", Decimal("2"), 10000, tax_rates=(rate,))],
        )
        invoice = issue_invoice(writer, draft_row)
        Customer.objects.filter(pk=customer.pk).update(name="Renamed")
    body = detail(client, invoice)
    assert invoice.reference in body
    assert "Globex" in body and "Springfield" in body and "Renamed" not in body
    assert "Consulting" in body
    assert "100.00 USD" in body
    assert "Sales (8.25%)" in body
    assert "200.00 USD" in body
    assert "16.50 USD" in body
    assert "216.50 USD" in body
    assert "Thanks!" in body
    assert "Issued" in body


def test_a_draft_detail_uses_the_live_customer_and_has_no_pdf_link(client: Client) -> None:
    """A draft has no frozen customer and no number; it offers no download.

    Args:
        client: Django test client fixture.
    """
    tenant, user = signed_in(client)
    invoice = draft(tenant, user.pk, make_customer(tenant, "Live Co"))
    body = detail(client, invoice)
    assert "Draft" in body and "Live Co" in body
    assert "/pdf/" not in body
    assert "Balance due" not in body


def test_the_detail_shows_the_payments_and_the_balance(client: Client) -> None:
    """Payments allocated to the invoice are listed and reduce the balance due.

    Args:
        client: Django test client fixture.
    """
    tenant, user = signed_in(client)
    with tenant_context(tenant.pk):
        writer = owner_principal(tenant, user.pk)
        invoice = issued_invoice(writer, Customer.objects.create(name="Paid Co"), 1000)
        payment = pay(writer, [(invoice, 400)])
    body = detail(client, invoice)
    assert "4.00 USD" in body
    assert "6.00 USD" in body
    assert payment.value_date.strftime("%b") in body


def test_a_credit_note_detail_names_the_original(client: Client) -> None:
    """A credit note says which invoice it corrects.

    Args:
        client: Django test client fixture.
    """
    tenant, user = signed_in(client)
    original = issue(tenant, user.pk, make_customer(tenant))
    with tenant_context(tenant.pk):
        note = draft_credit_note(owner_principal(tenant, user.pk), original)
    body = detail(client, note)
    assert "Credit note" in body
    assert original.reference in body


def test_the_detail_shows_times_in_the_tenant_timezone(client: Client) -> None:
    """The issue moment is rendered with the tenant zone abbreviation, not UTC.

    Args:
        client: Django test client fixture.
    """
    tenant, user = signed_in(client)
    tenant.timezone = "Pacific/Honolulu"
    tenant.save()
    invoice = issue(tenant, user.pk, make_customer(tenant))
    assert invoice.issued_at is not None
    local = timezone.localtime(invoice.issued_at, ZoneInfo("Pacific/Honolulu"))
    body = detail(client, invoice)
    assert local.strftime("%H:%M HST") in body
    assert "UTC" not in body


def test_an_unknown_invoice_is_a_404(client: Client) -> None:
    """An id that matches no invoice is a 404 on both pages.

    Args:
        client: Django test client fixture.
    """
    signed_in(client)
    assert client.get(f"/invoices/{UID}/").status_code == 404
    assert client.get(f"/invoices/{UID}/pdf/").status_code == 404


def test_a_viewer_opens_the_detail_and_the_pdf(client: Client) -> None:
    """Every role holds invoices:read, so a viewer opens both pages.

    Args:
        client: Django test client fixture.
    """
    tenant = viewer_signed_in(client)
    tenant.legal_name, tenant.address_line1 = "Viewer Inc.", "1 Main St"
    tenant.city, tenant.state, tenant.postal_code = "Austin", "TX", "78701"
    tenant.save()
    with tenant_context(tenant.pk):
        invoice = issued_invoice(
            owner_principal(tenant, make_user("boss").pk),
            Customer.objects.create(name="Seen Co"),
            1000,
        )
        render_invoice_pdf(str(tenant.pk), str(invoice.pk))
    assert client.get(f"/invoices/{invoice.pk}/").status_code == 200
    assert client.get(f"/invoices/{invoice.pk}/pdf/").status_code == 200


def test_the_pdf_is_the_stored_file_named_after_the_number(client: Client) -> None:
    """The download streams the stored bytes as an attachment named like the invoice.

    Args:
        client: Django test client fixture.
    """
    tenant, user = signed_in(client)
    invoice = issue(tenant, user.pk, make_customer(tenant))
    with tenant_context(tenant.pk):
        render_invoice_pdf(str(tenant.pk), str(invoice.pk))
        stored = Invoice.objects.get(pk=invoice.pk).pdf.read()
    response = client.get(f"/invoices/{invoice.pk}/pdf/")
    assert response.status_code == 200
    assert response.headers["Content-Type"] == "application/pdf"
    assert response.headers["Content-Disposition"] == (
        f'attachment; filename="{invoice.reference}.pdf"'
    )
    assert b"".join(response.streaming_content) == stored  # type: ignore[attr-defined]
    assert stored.startswith(b"%PDF")
    assert f'href="/invoices/{invoice.pk}/pdf/"' in detail(client, invoice)


def test_an_issued_invoice_without_a_pdf_says_it_is_not_ready(client: Client) -> None:
    """Before the task has rendered the file the download is a clear 404, and the page says so.

    Args:
        client: Django test client fixture.
    """
    tenant, user = signed_in(client)
    invoice = issue(tenant, user.pk, make_customer(tenant))
    response = client.get(f"/invoices/{invoice.pk}/pdf/")
    assert response.status_code == 404
    assert "not been rendered yet" in text(response)
    body = detail(client, invoice)
    assert "PDF is not ready yet" in body
    assert "/pdf/" not in body
    with tenant_context(tenant.pk):
        assert not Invoice.objects.get(pk=invoice.pk).pdf


def test_a_draft_has_no_pdf(client: Client) -> None:
    """A draft is never rendered, so its download is a 404 with a message.

    Args:
        client: Django test client fixture.
    """
    tenant, user = signed_in(client)
    invoice = draft(tenant, user.pk, make_customer(tenant))
    response = client.get(f"/invoices/{invoice.pk}/pdf/")
    assert response.status_code == 404
    assert "draft" in text(response)


def test_a_pdf_missing_from_storage_is_a_404_not_a_crash(client: Client) -> None:
    """When the file recorded on the invoice is gone from storage, the answer is a 404.

    Args:
        client: Django test client fixture.
    """
    tenant, user = signed_in(client)
    invoice = issue(tenant, user.pk, make_customer(tenant))
    with tenant_context(tenant.pk):
        render_invoice_pdf(str(tenant.pk), str(invoice.pk))
        Invoice.objects.get(pk=invoice.pk).pdf.delete(save=False)
    response = client.get(f"/invoices/{invoice.pk}/pdf/")
    assert response.status_code == 404
    assert "not been rendered yet" in text(response)


def pdf_block(body: str) -> str:
    """Cut the opening tag of the PDF block out of a page or fragment.

    Args:
        body: Page or fragment as text.

    Returns:
        The tag that carries the id invoice-pdf.
    """
    start = body.index('id="invoice-pdf"')
    return body[body.rindex("<", 0, start) : body.index(">", start)]


def test_an_issued_invoice_without_a_pdf_polls_until_it_is_ready(client: Client) -> None:
    """The PDF block asks for the page every two seconds and swaps only itself.

    Args:
        client: Django test client fixture.
    """
    tenant, user = signed_in(client)
    invoice = issue(tenant, user.pk, make_customer(tenant))
    tag = pdf_block(detail(client, invoice))
    assert f'hx-get="/invoices/{invoice.pk}/"' in tag
    assert 'hx-trigger="every 2s"' in tag
    assert 'hx-select="#invoice-pdf"' in tag
    assert 'hx-target="this"' in tag
    assert 'hx-swap="outerHTML"' in tag
    assert 'aria-live="polite"' in tag


def test_the_poller_stops_once_the_pdf_exists(client: Client) -> None:
    """A rendered PDF is a download link and the block no longer polls.

    Args:
        client: Django test client fixture.
    """
    tenant, user = signed_in(client)
    invoice = issue(tenant, user.pk, make_customer(tenant))
    with tenant_context(tenant.pk):
        render_invoice_pdf(str(tenant.pk), str(invoice.pk))
    body = detail(client, invoice)
    assert "hx-trigger" not in pdf_block(body)
    assert f'href="/invoices/{invoice.pk}/pdf/"' in body


def test_a_draft_has_no_poller(client: Client) -> None:
    """A draft never gets a PDF, so nothing polls.

    Args:
        client: Django test client fixture.
    """
    tenant, user = signed_in(client)
    invoice = draft(tenant, user.pk, make_customer(tenant))
    assert "hx-trigger" not in pdf_block(detail(client, invoice))


def test_an_htmx_get_of_the_detail_is_a_fragment_that_keeps_the_messages(
    client: Client,
) -> None:
    """A poll renders no layout and leaves the flash messages for the next full page.

    Args:
        client: Django test client fixture.
    """
    tenant, user = signed_in(client)
    invoice = issue(tenant, user.pk, make_customer(tenant))
    client.post(f"/invoices/{invoice.pk}/issue/")
    response = client.get(f"/invoices/{invoice.pk}/", headers=HTMX)
    fragment = text(response)
    assert response.status_code == 200
    assert "<html" not in fragment
    assert 'id="invoice-pdf"' in fragment
    assert 'id="invoice-status"' in fragment
    assert 'id="invoice-sends"' in fragment
    assert "could not be issued" not in fragment
    assert "could not be issued" in detail(client, invoice)
