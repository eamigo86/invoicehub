"""The invoice pages of the tenant UI: the list with filters and pagination."""

from datetime import date, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from billing.models import Customer, Invoice
from billing.services import DraftLine, draft_credit_note, issue_invoice, save_draft
from core.models import Currency
from tenancy.context import tenant_context
from tenancy.models import Tenant
from tests.test_payments import issued_invoice
from tests.test_tenant_selection import text
from tests.test_web_customers import make_customer, viewer_signed_in
from tests.test_web_dashboard import owner_principal, signed_in

pytestmark = pytest.mark.django_db(transaction=True)

HTMX = {"HX-Request": "true"}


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
    from tests.test_payments import pay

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
