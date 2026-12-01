"""Payment reminders: drafts of overdue invoices, edited until they are sent."""

import dataclasses
from collections.abc import Callable
from datetime import timedelta

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone

from billing.models import AuditEvent, Customer, Invoice, InvoiceEmail, Reminder
from billing.services import (
    InvalidTransition,
    list_reminders,
    save_reminder,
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
def later(monkeypatch: pytest.MonkeyPatch) -> Callable[[], None]:
    """Build a function that moves the service clock ten days ahead once invoices are issued.

    Args:
        monkeypatch: Pytest monkeypatch fixture.

    Returns:
        The function that moves the clock.
    """

    def move() -> None:
        ahead = timezone.now() + timedelta(days=10)
        monkeypatch.setattr("billing.services.timezone.now", lambda: ahead)

    return move


@pytest.fixture
def overdue(customer: Customer, writer: Principal, later: Callable[[], None]) -> Invoice:
    """Issue an invoice that is seven days past its due date.

    Args:
        customer: Customer of the tenant.
        writer: Principal allowed to write.
        later: Moves the clock ahead.

    Returns:
        The overdue invoice.
    """
    invoice = due_invoice(writer, customer, 1000, 3)
    later()
    return invoice


def new_reminder(invoice: Invoice, tone: str = Reminder.Tone.FRIENDLY) -> Reminder:
    """Build an unsaved reminder for an invoice.

    Args:
        invoice: Invoice to chase.
        tone: Tone of the message.

    Returns:
        The reminder.
    """
    return Reminder(invoice=invoice, tone=tone, subject="Payment due", body="Please pay.")


def test_a_draft_for_an_overdue_invoice_is_stored_and_audited(
    overdue: Invoice, writer: Principal
) -> None:
    """The reminder is saved without a delivery request and the audit names the user.

    Args:
        overdue: Overdue invoice.
        writer: Principal allowed to write.
    """
    reminder = save_reminder(writer, new_reminder(overdue))
    assert reminder.email is None
    assert list(list_reminders(writer)) == [reminder]
    event = AuditEvent.objects.get(action="reminder.drafted")
    assert (event.actor_kind, event.actor_user_id) == ("user", writer.user_id)
    assert (event.entity, event.entity_id) == ("reminder", reminder.pk)
    assert event.after == {
        "invoice_id": str(overdue.pk),
        "tone": "friendly",
        "subject": "Payment due",
        "body": "Please pay.",
    }


def test_the_assistant_drafts_as_ai_keeping_the_user(overdue: Invoice, writer: Principal) -> None:
    """A principal acting through the assistant is recorded as ai with the user id.

    Args:
        overdue: Overdue invoice.
        writer: Principal allowed to write.
    """
    save_reminder(dataclasses.replace(writer, via_ai=True), new_reminder(overdue))
    event = AuditEvent.objects.get(action="reminder.drafted")
    assert (event.actor_kind, event.actor_user_id) == ("ai", writer.user_id)


def test_a_draft_invoice_gets_no_reminder(
    customer: Customer, writer: Principal, later: Callable[[], None]
) -> None:
    """An invoice that was never issued is refused.

    Args:
        customer: Customer of the tenant.
        writer: Principal allowed to write.
        later: Moves the clock ahead.
    """
    invoice = Invoice.objects.create(
        customer=customer, currency="USD", due_date=timezone.localdate() - timedelta(days=5)
    )
    later()
    with pytest.raises(ValidationError):
        save_reminder(writer, new_reminder(invoice))
    assert not Reminder.objects.exists()


def test_a_paid_invoice_gets_no_reminder(overdue: Invoice, writer: Principal) -> None:
    """An invoice that was paid in full is refused.

    Args:
        overdue: Overdue invoice.
        writer: Principal allowed to write.
    """
    pay(writer, [(overdue, 1000)])
    with pytest.raises(ValidationError):
        save_reminder(writer, new_reminder(overdue))
    assert not AuditEvent.objects.filter(action="reminder.drafted").exists()


def test_an_invoice_not_yet_due_gets_no_reminder(customer: Customer, writer: Principal) -> None:
    """An issued invoice whose due date is ahead is refused.

    Args:
        customer: Customer of the tenant.
        writer: Principal allowed to write.
    """
    invoice = due_invoice(writer, customer, 1000, 30)
    with pytest.raises(ValidationError):
        save_reminder(writer, new_reminder(invoice))


def test_a_viewer_cannot_draft_but_can_list(
    overdue: Invoice, reader: Principal, writer: Principal
) -> None:
    """Drafting needs invoices:write and listing needs invoices:read.

    Args:
        overdue: Overdue invoice.
        reader: Principal allowed to read.
        writer: Principal allowed to write.
    """
    with pytest.raises(PermissionDenied):
        save_reminder(reader, new_reminder(overdue))
    reminder = save_reminder(writer, new_reminder(overdue))
    assert list(list_reminders(reader)) == [reminder]
    with pytest.raises(PermissionDenied):
        list_reminders(Principal(reader.tenant_id, frozenset()))


def test_editing_a_draft_audits_before_and_after(overdue: Invoice, writer: Principal) -> None:
    """Tone, subject and body change and the audit keeps both states.

    Args:
        overdue: Overdue invoice.
        writer: Principal allowed to write.
    """
    reminder = save_reminder(writer, new_reminder(overdue))
    edited = Reminder.objects.get(pk=reminder.pk)
    edited.tone, edited.subject, edited.body = Reminder.Tone.FIRM, "Second notice", "Pay now."
    save_reminder(writer, edited)
    event = AuditEvent.objects.get(action="reminder.updated")
    assert event.before == {"tone": "friendly", "subject": "Payment due", "body": "Please pay."}
    assert event.after == {"tone": "firm", "subject": "Second notice", "body": "Pay now."}
    assert Reminder.objects.get(pk=reminder.pk).subject == "Second notice"


def test_editing_cannot_move_a_draft_to_another_invoice(
    overdue: Invoice, writer: Principal, customer: Customer
) -> None:
    """Only tone, subject and body change; the stored invoice is kept.

    Args:
        overdue: Overdue invoice.
        writer: Principal allowed to write.
        customer: Customer of the tenant.
    """
    reminder = save_reminder(writer, new_reminder(overdue))
    other = due_invoice(writer, customer, 500, 3)
    edited = Reminder.objects.get(pk=reminder.pk)
    edited.invoice = other
    edited.subject = "Changed"
    save_reminder(writer, edited)
    assert Reminder.objects.get(pk=reminder.pk).invoice_id == overdue.pk


def test_an_edit_that_changes_nothing_records_nothing(overdue: Invoice, writer: Principal) -> None:
    """Saving the stored values again leaves the audit log alone.

    Args:
        overdue: Overdue invoice.
        writer: Principal allowed to write.
    """
    reminder = save_reminder(writer, new_reminder(overdue))
    save_reminder(writer, Reminder.objects.get(pk=reminder.pk))
    assert not AuditEvent.objects.filter(action="reminder.updated").exists()


def attach_email(reminder: Reminder, key: str = "k") -> InvoiceEmail:
    """Link a reminder to a new delivery request of its invoice.

    Args:
        reminder: Reminder that was sent.
        key: Idempotency key of the request.

    Returns:
        The request.
    """
    email: InvoiceEmail = InvoiceEmail.objects.create(
        invoice=reminder.invoice, idempotency_key=key, recipients=["ap@example.com"]
    )
    Reminder.objects.filter(pk=reminder.pk).update(email=email)
    return email


def test_a_sent_reminder_cannot_be_edited(overdue: Invoice, writer: Principal) -> None:
    """Once a delivery request exists, editing is refused.

    Args:
        overdue: Overdue invoice.
        writer: Principal allowed to write.
    """
    reminder = save_reminder(writer, new_reminder(overdue))
    attach_email(reminder)
    sent = Reminder.objects.get(pk=reminder.pk)
    sent.subject = "Late edit"
    with pytest.raises(InvalidTransition):
        save_reminder(writer, sent)
    assert Reminder.objects.get(pk=reminder.pk).subject == "Payment due"


def test_two_reminders_cannot_share_one_email_but_drafts_coexist(
    overdue: Invoice, writer: Principal
) -> None:
    """The delivery request is unique within the tenant while drafts have none.

    Args:
        overdue: Overdue invoice.
        writer: Principal allowed to write.
    """
    first = save_reminder(writer, new_reminder(overdue))
    second = save_reminder(writer, new_reminder(overdue, Reminder.Tone.URGENT))
    assert Reminder.objects.filter(email__isnull=True).count() == 2
    email = attach_email(first)
    with pytest.raises(IntegrityError), transaction.atomic():
        Reminder.objects.filter(pk=second.pk).update(email=email)
