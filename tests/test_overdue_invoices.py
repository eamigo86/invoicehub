"""The overdue invoices service: owed invoices past their due date, with balance and age."""

from collections.abc import Callable
from datetime import timedelta
from decimal import Decimal

import pytest
from django.core.exceptions import PermissionDenied
from django.utils import timezone

from billing.models import Customer, Invoice
from billing.services import (
    DraftLine,
    draft_credit_note,
    issue_invoice,
    list_overdue_invoices,
)
from tenancy.models import Tenant
from tenancy.permissions import Permission, Principal
from tests.test_payments import pay
from tests.test_reconciliation_apply import due_invoice

pytestmark = pytest.mark.django_db


@pytest.fixture
def reader(tenant: Tenant) -> Principal:
    """Build a principal that may only read invoices.

    Args:
        tenant: Active tenant.

    Returns:
        The principal.
    """
    return Principal(tenant.pk, frozenset({Permission.INVOICES_READ}))


@pytest.fixture
def ten_days_later(monkeypatch: pytest.MonkeyPatch) -> Callable[[], None]:
    """Build a function that moves the clock ten days ahead once the invoices are issued.

    Args:
        monkeypatch: Pytest monkeypatch fixture.

    Returns:
        The function that moves the clock.
    """

    def move() -> None:
        later = timezone.now() + timedelta(days=10)
        monkeypatch.setattr("billing.services.timezone.now", lambda: later)

    return move


def test_an_overdue_invoice_is_listed_with_its_balance_and_age(
    customer: Customer,
    writer: Principal,
    reader: Principal,
    ten_days_later: Callable[[], None],
) -> None:
    """The row carries what is still owed in cents and the whole days since the due date.

    Args:
        customer: Customer of the tenant.
        writer: Principal allowed to write.
        reader: Principal allowed to read.
        ten_days_later: Moves the clock ten days ahead.
    """
    invoice = due_invoice(writer, customer, 1000, 3)
    ten_days_later()
    row = list_overdue_invoices(reader).values("pk", "due", "days_overdue").get()  # type: ignore[misc]
    assert row == {"pk": invoice.pk, "due": 1000, "days_overdue": 7}
    assert type(row["days_overdue"]) is int


def test_only_owed_invoices_past_their_due_date_are_listed(
    customer: Customer,
    writer: Principal,
    reader: Principal,
    ten_days_later: Callable[[], None],
) -> None:
    """Not yet due, paid, draft, voided invoices and credit notes are left out.

    Args:
        customer: Customer of the tenant.
        writer: Principal allowed to write.
        reader: Principal allowed to read.
        ten_days_later: Moves the clock ten days ahead.
    """
    overdue = due_invoice(writer, customer, 1000, 1)
    due_invoice(writer, customer, 2000, 10)
    due_invoice(writer, customer, 3000, 20)
    paid = due_invoice(writer, customer, 4000, 1)
    voided = due_invoice(writer, customer, 5000, 1)
    Invoice.objects.create(customer=customer, total=9999, due_date=timezone.localdate())
    pay(writer, [(paid, 4000)])
    credit_note = issue_invoice(writer, draft_credit_note(writer, voided))
    assert credit_note.kind == Invoice.Kind.CREDIT_NOTE
    ten_days_later()
    assert list(list_overdue_invoices(reader)) == [overdue]


def test_a_partly_paid_invoice_is_listed_with_the_remaining_balance(
    customer: Customer,
    writer: Principal,
    reader: Principal,
    ten_days_later: Callable[[], None],
) -> None:
    """Payments and issued credit notes lower the balance of the row.

    Args:
        customer: Customer of the tenant.
        writer: Principal allowed to write.
        reader: Principal allowed to read.
        ten_days_later: Moves the clock ten days ahead.
    """
    partly = due_invoice(writer, customer, 2000, 1)
    credited = due_invoice(writer, customer, 3000, 2)
    pay(writer, [(partly, 500)])
    issue_invoice(
        writer, draft_credit_note(writer, credited, [DraftLine("Credit", Decimal(1), 700)])
    )
    ten_days_later()
    assert dict(list_overdue_invoices(reader).values_list("pk", "due")) == {  # type: ignore[misc]
        partly.pk: 1500,
        credited.pk: 2300,
    }


def test_min_days_keeps_the_invoices_at_least_that_overdue(
    customer: Customer,
    writer: Principal,
    reader: Principal,
    ten_days_later: Callable[[], None],
) -> None:
    """An invoice ten days overdue passes min_days of ten but not eleven; zero acts as one.

    Args:
        customer: Customer of the tenant.
        writer: Principal allowed to write.
        reader: Principal allowed to read.
        ten_days_later: Moves the clock ten days ahead.
    """
    invoice = due_invoice(writer, customer, 1000, 0)
    ten_days_later()
    assert list(list_overdue_invoices(reader, min_days=10)) == [invoice]
    assert list(list_overdue_invoices(reader, min_days=11)) == []
    assert list(list_overdue_invoices(reader, min_days=0)) == [invoice]


def test_the_oldest_due_date_comes_first_then_the_reference(
    customer: Customer,
    writer: Principal,
    reader: Principal,
    ten_days_later: Callable[[], None],
) -> None:
    """Rows are ordered by due date, and by reference within the same day.

    Args:
        customer: Customer of the tenant.
        writer: Principal allowed to write.
        reader: Principal allowed to read.
        ten_days_later: Moves the clock ten days ahead.
    """
    newer = due_invoice(writer, customer, 1000, 5)
    older = due_invoice(writer, customer, 1000, 2)
    same_day = due_invoice(writer, customer, 1000, 2)
    ten_days_later()
    assert list(list_overdue_invoices(reader)) == [older, same_day, newer]


def test_list_overdue_invoices_requires_invoices_read(tenant: Tenant) -> None:
    """A principal without invoices:read, or none, is refused.

    Args:
        tenant: Active tenant.
    """
    with pytest.raises(PermissionDenied):
        list_overdue_invoices(Principal(tenant.pk, frozenset({Permission.INVOICES_WRITE})))
    with pytest.raises(PermissionDenied):
        list_overdue_invoices(None)
