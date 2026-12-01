"""The billed totals service: what was invoiced and credited per customer over a period."""

from datetime import UTC, date, datetime, time
from decimal import Decimal
from unittest import mock

import pytest
from django.core.exceptions import PermissionDenied

from billing.models import Customer, Invoice
from billing.services import (
    BilledTotal,
    DraftLine,
    billed_totals,
    draft_credit_note,
    issue_invoice,
    save_draft,
)
from core.models import Currency
from tenancy.models import Tenant
from tenancy.permissions import Permission, Principal

pytestmark = pytest.mark.django_db

START = date(2026, 4, 1)
END = date(2026, 6, 30)


def issue_on(writer: Principal, draft: Invoice, day: date) -> Invoice:
    """Issue a draft as if today were the given day in the timezone of the tenant.

    Args:
        writer: Principal allowed to write invoices.
        draft: Draft invoice or credit note to issue.
        day: Day to issue on; the clock is set to noon UTC, the same day in the Americas.

    Returns:
        The issued document.
    """
    moment = datetime.combine(day, time(12), tzinfo=UTC)
    with mock.patch("django.utils.timezone.now", return_value=moment):
        return issue_invoice(writer, draft)


def invoice_on(
    writer: Principal,
    customer: Customer,
    cents: int,
    day: date,
    currency: str = Currency.USD,
    due: date | None = None,
) -> Invoice:
    """Draft and issue an invoice of one line on a given day.

    Args:
        writer: Principal allowed to write invoices.
        customer: Customer to invoice.
        cents: Price of the single line, which is also the total.
        day: Issue day.
        currency: Currency of the invoice.
        due: Due date, or the default payment term when omitted.

    Returns:
        The issued invoice.
    """
    draft = save_draft(
        writer,
        Invoice(customer=customer, currency=currency, due_date=due),
        [DraftLine("Work", Decimal(1), cents)],
    )
    return issue_on(writer, draft, day)


def credit_on(writer: Principal, original: Invoice, cents: int | None, day: date) -> Invoice:
    """Issue a credit note on a given day, partial or for the whole original.

    Args:
        writer: Principal allowed to write invoices.
        original: Invoice to credit.
        cents: Amount of a partial credit, or None to credit the whole original.
        day: Issue day.

    Returns:
        The issued credit note.
    """
    lines = None if cents is None else [DraftLine("Credit", Decimal(1), cents)]
    return issue_on(writer, draft_credit_note(writer, original, lines), day)


def test_documents_issued_in_the_period_are_added_per_customer_and_currency(
    writer: Principal, customer: Customer
) -> None:
    """Invoices and credit notes add up per customer and currency; the rest is left out.

    Drafts and documents issued the day before the start or after the end are not counted.
    Rows are ordered by currency, then by net from highest, and list their references in
    issue order.

    Args:
        writer: Principal allowed to write invoices.
        customer: Customer of the tenant, which gets USD and CAD invoices.
    """
    other = Customer.objects.create(name="Bluebird Bakery")
    invoice_on(writer, customer, 9900, date(2026, 3, 31))
    first = invoice_on(writer, customer, 100000, START)
    cad = invoice_on(writer, customer, 400000, date(2026, 5, 10), Currency.CAD)
    second = invoice_on(writer, customer, 250000, date(2026, 6, 10))
    credit = credit_on(writer, second, 30000, date(2026, 6, 20))
    small = invoice_on(writer, other, 70000, END)
    invoice_on(writer, customer, 5500, date(2026, 7, 1))
    save_draft(writer, Invoice(customer=customer), [DraftLine("Draft", Decimal(1), 123)])

    assert billed_totals(writer, START, END) == [
        BilledTotal(customer.pk, customer.name, "CAD", 1, 400000, 0, (cad.reference,)),
        BilledTotal(
            customer.pk,
            customer.name,
            "USD",
            2,
            350000,
            30000,
            (first.reference, second.reference, credit.reference),
        ),
        BilledTotal(other.pk, "Bluebird Bakery", "USD", 1, 70000, 0, (small.reference,)),
    ]


def test_the_net_is_invoiced_minus_credited(writer: Principal, customer: Customer) -> None:
    """A voided invoice still counts as issued, and its full credit note cancels it out.

    Args:
        writer: Principal allowed to write invoices.
        customer: Customer of the tenant.
    """
    voided = invoice_on(writer, customer, 80000, START)
    credit_on(writer, voided, None, START)
    [total] = billed_totals(writer, START, END)
    assert (total.invoiced, total.credited, total.net) == (80000, 80000, 0)


def test_a_customer_filter_keeps_only_that_customer(writer: Principal, customer: Customer) -> None:
    """With a customer id only the rows of that customer are returned.

    Args:
        writer: Principal allowed to write invoices.
        customer: Customer of the tenant.
    """
    other = Customer.objects.create(name="Bluebird Bakery")
    invoice_on(writer, customer, 1000, START)
    invoice_on(writer, other, 2000, START)
    assert [t.customer_name for t in billed_totals(writer, START, END, other.pk)] == [other.name]


def test_billed_totals_require_invoices_read(tenant: Tenant) -> None:
    """A principal without invoices:read is refused.

    Args:
        tenant: Active tenant.
    """
    blind = Principal(tenant.pk, frozenset({Permission.INVOICES_WRITE}))
    with pytest.raises(PermissionDenied):
        billed_totals(blind, START, END)
