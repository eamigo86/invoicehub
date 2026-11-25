"""The dashboard read services: what counts as open, overdue and waiting for review."""

from datetime import timedelta
from decimal import Decimal

import pytest
from django.core.exceptions import PermissionDenied
from django.utils import timezone

from billing.models import Customer, Invoice
from billing.services import (
    CurrencyTotal,
    DraftLine,
    draft_credit_note,
    invoice_summary,
    issue_invoice,
)
from core.models import Currency
from reconciliation.models import BankAccount, MatchProposal, ReconciliationRun
from reconciliation.services import reconciliation_summary
from tenancy.models import Tenant
from tenancy.permissions import Permission, Principal
from tests.test_payments import issued_invoice, pay
from tests.test_reconciliation_apply import due_invoice, propose
from tests.test_reconciliation_engine import make_tx

pytestmark = pytest.mark.django_db


def reader_of(tenant: Tenant) -> Principal:
    """Build a principal that may only read invoices.

    Args:
        tenant: Tenant the principal acts in.

    Returns:
        The principal.
    """
    return Principal(tenant.pk, frozenset({Permission.INVOICES_READ}))


def test_open_invoices_are_the_payable_ones_with_a_balance(
    tenant: Tenant, customer: Customer, writer: Principal
) -> None:
    """Drafts, paid and voided invoices are not open; payments and credits lower the amount due.

    Args:
        tenant: Active tenant.
        customer: Customer of the tenant.
        writer: Principal allowed to write.
    """
    issued_invoice(writer, customer, 1000)
    partly = issued_invoice(writer, customer, 2000)
    credited = issued_invoice(writer, customer, 3000)
    paid = issued_invoice(writer, customer, 4000)
    voided = issued_invoice(writer, customer, 5000)
    Invoice.objects.create(customer=customer, currency=Currency.USD, total=9999)
    pay(writer, [(partly, 500)])
    pay(writer, [(paid, 4000)])
    issue_invoice(
        writer, draft_credit_note(writer, credited, [DraftLine("Credit", Decimal(1), 700)])
    )
    issue_invoice(writer, draft_credit_note(writer, voided))
    summary = invoice_summary(reader_of(tenant))
    assert summary.open == [CurrencyTotal("USD", 3, 1000 + 1500 + 2300)]
    assert summary.overdue == []


def test_overdue_invoices_are_the_open_ones_past_their_due_date(
    tenant: Tenant, customer: Customer, writer: Principal, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only an open invoice due before today counts, for what is still owed on it.

    Args:
        tenant: Active tenant.
        customer: Customer of the tenant.
        writer: Principal allowed to write.
        monkeypatch: Pytest monkeypatch fixture, used to move the clock ten days ahead.
    """
    made = [
        due_invoice(writer, customer, cents, days)
        for cents, days in [(1000, 20), (2000, 3), (4000, 9), (8000, 2), (16000, 10)]
    ]
    pay(writer, [(made[1], 500)])
    pay(writer, [(made[3], 8000)])
    later = timezone.now() + timedelta(days=10)
    monkeypatch.setattr("billing.services.timezone.now", lambda: later)
    summary = invoice_summary(reader_of(tenant))
    assert summary.open == [CurrencyTotal("USD", 4, 1000 + 1500 + 4000 + 16000)]
    assert summary.overdue == [CurrencyTotal("USD", 2, 1500 + 4000)]


def test_totals_are_kept_apart_per_currency(
    tenant: Tenant, customer: Customer, writer: Principal
) -> None:
    """Amounts in different currencies are never added together; the result is ordered by code.

    Args:
        tenant: Active tenant.
        customer: Customer of the tenant.
        writer: Principal allowed to write.
    """
    issued_invoice(writer, customer, 1000, Currency.USD)
    issued_invoice(writer, customer, 700, Currency.CAD)
    issued_invoice(writer, customer, 300, Currency.CAD)
    assert invoice_summary(reader_of(tenant)).open == [
        CurrencyTotal("CAD", 2, 1000),
        CurrencyTotal("USD", 1, 1000),
    ]


def test_invoice_summary_requires_invoices_read(tenant: Tenant) -> None:
    """A principal without invoices:read, or none, is refused.

    Args:
        tenant: Active tenant.
    """
    with pytest.raises(PermissionDenied):
        invoice_summary(Principal(tenant.pk, frozenset({Permission.INVOICES_WRITE})))
    with pytest.raises(PermissionDenied):
        invoice_summary(None)


def test_the_reconciliation_summary_counts_pending_proposals_and_finds_the_last_run(
    tenant: Tenant, customer: Customer, writer: Principal, account: BankAccount
) -> None:
    """Only pending proposals wait for review, and the newest run is the last one.

    Args:
        tenant: Active tenant.
        customer: Customer of the tenant.
        writer: Principal allowed to write.
        account: Bank account of the tenant.
    """
    empty = reconciliation_summary(reader_of(tenant))
    assert (empty.pending_proposals, empty.last_run) == (0, None)
    invoice = issued_invoice(writer, customer, 1000)
    waiting = propose("1:1", [make_tx(account, 1000, tag="a")], [invoice])
    rejected = propose("1:1", [make_tx(account, 1000, tag="b")], [invoice])
    MatchProposal.objects.filter(pk=rejected.pk).update(state=MatchProposal.State.REJECTED)
    last = ReconciliationRun.objects.create(config={}, status=ReconciliationRun.Status.FAILED)
    summary = reconciliation_summary(reader_of(tenant))
    assert summary.pending_proposals == 1
    assert waiting.state == MatchProposal.State.PENDING
    assert summary.last_run == last


def test_reconciliation_summary_requires_invoices_read(tenant: Tenant) -> None:
    """A principal without invoices:read, or none, is refused.

    Args:
        tenant: Active tenant.
    """
    with pytest.raises(PermissionDenied):
        reconciliation_summary(Principal(tenant.pk, frozenset()))
    with pytest.raises(PermissionDenied):
        reconciliation_summary(None)
