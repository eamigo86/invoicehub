"""The payment behavior service: how often each customer pays after the due date."""

from datetime import date

import pytest
from django.core.exceptions import PermissionDenied

from billing.models import Customer, Invoice, Payment
from billing.services import PaymentBehavior, payment_behavior, record_payment
from core.models import Currency
from tenancy.models import Tenant
from tenancy.permissions import Permission, Principal
from tests.test_billed_totals import invoice_on

pytestmark = pytest.mark.django_db


def pay_on(writer: Principal, invoice: Invoice, cents: int, day: date) -> Payment:
    """Record a payment dated on a given day and apply all of it to one invoice.

    Args:
        writer: Principal allowed to write invoices.
        invoice: Invoice the payment goes to.
        cents: Amount of the payment.
        day: Value date of the payment.

    Returns:
        The recorded payment.
    """
    payment = Payment(amount=cents, currency=Currency.USD, value_date=day)
    return record_payment(writer, payment, [(invoice, cents)])


def test_each_customer_gets_its_paid_late_and_overdue_counts(
    writer: Principal, customer: Customer
) -> None:
    """A paid invoice is late when its last payment is after the due date.

    The average of the days late is rounded half up. Invoices still open but not due, and
    customers with only those, are left out. Rows are ordered by customer name.

    Args:
        writer: Principal allowed to write invoices.
        customer: Customer of the tenant, named Bolt.
    """
    bakery = Customer.objects.create(name="Bluebird Bakery")
    later = Customer.objects.create(name="Kestrel Logistics")
    on_time = invoice_on(writer, customer, 1000, date(2026, 3, 2), due=date(2026, 4, 1))
    pay_on(writer, on_time, 1000, date(2026, 3, 30))
    in_two = invoice_on(writer, customer, 2000, date(2026, 3, 10), due=date(2026, 4, 9))
    pay_on(writer, in_two, 500, date(2026, 4, 1))
    pay_on(writer, in_two, 1500, date(2026, 4, 20))
    overdue = invoice_on(writer, customer, 3000, date(2026, 5, 1), due=date(2026, 5, 31))
    fourteen = invoice_on(writer, bakery, 4000, date(2026, 5, 2), due=date(2026, 6, 1))
    pay_on(writer, fourteen, 4000, date(2026, 6, 15))
    one = invoice_on(writer, bakery, 5000, date(2026, 5, 11), due=date(2026, 6, 10))
    pay_on(writer, one, 5000, date(2026, 6, 11))
    invoice_on(writer, later, 6000, date(2026, 6, 1), due=date(2099, 1, 1))

    assert payment_behavior(writer) == [
        PaymentBehavior(
            bakery.pk, "Bluebird Bakery", 2, 2, 8, 0, (fourteen.reference, one.reference), ()
        ),
        PaymentBehavior(
            customer.pk, "Bolt", 2, 1, 11, 1, (in_two.reference,), (overdue.reference,)
        ),
    ]


def test_a_partly_paid_invoice_is_not_paid_yet(writer: Principal, customer: Customer) -> None:
    """Only invoices paid in full count as paid; a part payment changes nothing.

    Args:
        writer: Principal allowed to write invoices.
        customer: Customer of the tenant.
    """
    invoice = invoice_on(writer, customer, 2000, date(2026, 3, 2), due=date(2099, 1, 1))
    pay_on(writer, invoice, 500, date(2026, 3, 30))
    assert payment_behavior(writer) == []


def test_a_customer_filter_keeps_only_that_customer(writer: Principal, customer: Customer) -> None:
    """With a customer id only that customer's row is returned.

    Args:
        writer: Principal allowed to write invoices.
        customer: Customer of the tenant.
    """
    other = Customer.objects.create(name="Bluebird Bakery")
    for who in (customer, other):
        invoice = invoice_on(writer, who, 1000, date(2026, 3, 2), due=date(2026, 4, 1))
        pay_on(writer, invoice, 1000, date(2026, 3, 30))
    assert [row.customer_name for row in payment_behavior(writer, other.pk)] == [other.name]


def test_payment_behavior_requires_invoices_read(tenant: Tenant) -> None:
    """A principal without invoices:read is refused.

    Args:
        tenant: Active tenant.
    """
    blind = Principal(tenant.pk, frozenset({Permission.INVOICES_WRITE}))
    with pytest.raises(PermissionDenied):
        payment_behavior(blind)
