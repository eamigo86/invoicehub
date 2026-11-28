"""The demo seed: the demo user, the statement it builds and how the engine reads it."""

from unittest.mock import MagicMock

import pytest
from allauth.account.models import EmailAddress

from accounts.models import User
from billing.models import Invoice
from reconciliation import seed
from reconciliation.models import (
    BankAccount,
    BankStatementImport,
    BankTransaction,
    MatchProposal,
    ReconciliationRun,
)
from reconciliation.parsing import parse_statement
from reconciliation.seed import (
    DEMO_COMPANY,
    DEMO_EMAIL,
    DEMO_PASSWORD,
    FEE_INVOICE_CENTS,
    GROUP_CENTS,
    RETAINER_CENTS,
    SPLIT_CENTS,
    WIRE_FEE_CENTS,
    Demo,
    seed_demo,
)
from reconciliation.services import run_reconciliation
from reconciliation.tasks import import_statement, reconcile_run
from tenancy.context import tenant_context
from tenancy.models import Membership, Tenant
from tenancy.permissions import Principal

pytestmark = pytest.mark.django_db

MAPPING = {
    "date_column": "Date",
    "amount_column": "Amount",
    "description_column": "Description",
    "payer_column": "Payer",
    "date_format": "%m/%d/%Y",
}


def test_the_demo_user_owns_a_tenant_and_can_open_the_admin() -> None:
    """The demo user is a staff superuser with a verified primary email who owns the company."""
    demo = seed_demo()
    user = User.objects.get(pk=demo.user_id)
    assert user.is_staff and user.is_superuser
    assert user.check_password(DEMO_PASSWORD)
    assert EmailAddress.objects.filter(
        user=user, email=DEMO_EMAIL, primary=True, verified=True
    ).exists()
    membership = Membership.objects.get(user=user)
    assert membership.role == Membership.Role.OWNER
    assert membership.tenant.name == DEMO_COMPANY
    assert membership.tenant_id == demo.tenant_id


def test_the_statement_has_a_row_for_every_story() -> None:
    """The CSV holds four exact rows, a typo, the retainer pair, and the fee, group and split."""
    demo = seed_demo()
    rows = parse_statement(demo.statement, MAPPING, "demo")
    assert len(rows) == 13
    case_totals = {RETAINER_CENTS, FEE_INVOICE_CENTS, *GROUP_CENTS, SPLIT_CENTS[0]}
    with tenant_context(demo.tenant_id):
        pair = list(Invoice.objects.filter(total=RETAINER_CENTS, status=Invoice.Status.ISSUED))
        open_invoices = {
            invoice.reference: (invoice.balance_due(), invoice.customer_details["name"])
            for invoice in Invoice.objects.exclude(total__in=case_totals).filter(
                kind=Invoice.Kind.INVOICE, status__in=Invoice.PAYABLE_STATUSES
            )
            if invoice.balance_due() > 0
        }
        by_total = {
            total: Invoice.objects.get(total=total, status=Invoice.Status.ISSUED)
            for total in (FEE_INVOICE_CENTS, *GROUP_CENTS, SPLIT_CENTS[0])
        }
    exact = [r for r in rows if r.description.removeprefix("ACH PAYMENT ") in open_invoices]
    assert len(exact) == 4
    for row in exact:
        assert (row.amount, row.payer) == open_invoices[
            row.description.removeprefix("ACH PAYMENT ")
        ]
    assert len(pair) == 2 and pair[0].customer_id == pair[1].customer_id
    [pair_row] = [r for r in rows if r.amount == RETAINER_CENTS]
    assert all(invoice.reference in pair_row.description for invoice in pair)
    assert pair_row.payer == pair[0].customer_details["name"]

    fee_invoice = by_total[FEE_INVOICE_CENTS]
    [fee_row] = [r for r in rows if r.amount == FEE_INVOICE_CENTS - WIRE_FEE_CENTS]
    assert fee_row.description == f"WIRE PAYMENT {fee_invoice.reference}"
    assert fee_row.payer == fee_invoice.customer_details["name"]

    first, second = by_total[GROUP_CENTS[0]], by_total[GROUP_CENTS[1]]
    assert first.customer_id == second.customer_id
    [group_row] = [r for r in rows if r.amount == sum(GROUP_CENTS)]
    assert group_row.description == f"ACH PAYMENT {first.reference} {second.reference}"
    assert group_row.payer == first.customer_details["name"]

    split_invoice = by_total[SPLIT_CENTS[0]]
    split_rows = [r for r in rows if r.description == f"ACH PAYMENT {split_invoice.reference}"]
    assert sorted(r.amount for r in split_rows) == sorted(
        [SPLIT_CENTS[1], SPLIT_CENTS[0] - SPLIT_CENTS[1]]
    )
    assert {r.payer for r in split_rows} == {split_invoice.customer_details["name"]}

    case_rows = [fee_row, group_row, *split_rows]
    others = [r for r in rows if r not in [*exact, pair_row, *case_rows]]
    assert sorted((r.description, r.amount) for r in others if r.amount < 0) == [
        ("MONTHLY SERVICE FEE", -2_500)
    ]
    credits = {r.description: r for r in others if r.amount > 0}
    assert credits["STRIPE TRANSFER"].amount == 231_840
    assert credits["INTEREST PAYMENT"].amount == 87
    typo = next(r for r in credits.values() if r.description.startswith("ACH PAYMENT INV-"))
    assert typo.amount > 0 and len(others) == 4


@pytest.fixture
def reconciled(
    auto_apply: None,
    enqueued_import: MagicMock,
    enqueued_reconcile: MagicMock,
    django_capture_on_commit_callbacks: object,
) -> Demo:
    """Seed the demo, import its statement and reconcile it with auto-apply on.

    Args:
        auto_apply: Fixture that turns auto-apply on.
        enqueued_import: Mock standing in for the import task delay.
        enqueued_reconcile: Mock standing in for the run task delay.
        django_capture_on_commit_callbacks: Fixture that runs on-commit callbacks.

    Returns:
        The demo that was seeded, imported and reconciled.
    """
    enqueued_import.side_effect = import_statement
    enqueued_reconcile.side_effect = reconcile_run
    with django_capture_on_commit_callbacks(execute=True):  # type: ignore[operator]
        demo = seed_demo()
    with tenant_context(demo.tenant_id):
        principal = Principal.from_membership(Membership.objects.get(user_id=demo.user_id))
        with django_capture_on_commit_callbacks(execute=True):  # type: ignore[operator]
            run_reconciliation(principal)
    return demo


def test_reconciling_the_demo_gives_every_outcome(reconciled: Demo) -> None:
    """Auto, suggested, ambiguous and unmatched results all come out of the demo statement.

    Args:
        reconciled: The demo, seeded, imported and reconciled.
    """
    with tenant_context(reconciled.tenant_id):
        statement = BankStatementImport.objects.get(pk=reconciled.statement_import_id)
        run = ReconciliationRun.objects.get()
        counters = (
            run.auto_count,
            run.applied_count,
            run.suggested_count,
            run.ambiguous_count,
            run.unmatched_transactions,
        )
        pending = list(
            MatchProposal.objects.filter(state=MatchProposal.State.PENDING).values_list(
                "engine_status", flat=True
            )
        )
        paid = Invoice.objects.filter(status=Invoice.Status.PAID).count()
        unmatched_invoices = run.unmatched_invoices
    assert (statement.status, statement.rows_read) == (BankStatementImport.Status.COMPLETED, 13)
    assert counters == (6, 6, 1, 1, 3)
    assert sorted(pending) == ["ambiguous", "suggested"]
    assert (
        paid == 4 + 3 + 2
    )  # four exact, the group's two and the split's one, plus two the seed paid
    # the two oldest, the retainer the ambiguous proposal did not pick, and the fee invoice,
    # which tolerance 0 leaves out (the typo invoice is held by the suggested proposal)
    assert unmatched_invoices == 4


def _proposals_for(total: int) -> list[tuple[object, ...]]:
    """Describe the proposals that link the invoice with the given total.

    Args:
        total: Total in cents of an issued demo invoice, unique among them.

    Returns:
        One tuple per proposal: kind, engine status, state, rounded score, breakdown, residual,
        sorted invoice totals and sorted transaction amounts.
    """
    invoice = Invoice.objects.get(total=total, kind=Invoice.Kind.INVOICE)
    return [
        (
            proposal.kind,
            proposal.engine_status,
            proposal.state,
            round(proposal.score, 3),
            proposal.breakdown,
            proposal.residual,
            sorted(proposal.invoices.values_list("total", flat=True)),
            sorted(proposal.transactions.values_list("amount", flat=True)),
        )
        for proposal in MatchProposal.objects.filter(invoices=invoice).order_by("created_at")
    ]


def test_the_fee_case_as_the_engine_reads_it(reconciled: Demo) -> None:
    """One invoice paid by one transfer that quotes it, short by the wire fee.

    Args:
        reconciled: The demo, seeded, imported and reconciled.
    """
    with tenant_context(reconciled.tenant_id):
        # With the default tolerance of 0 the fee makes the amounts differ, so the engine
        # proposes nothing, not even a suggestion, although the reference is exact.
        assert _proposals_for(FEE_INVOICE_CENTS) == []
        fee_invoice = Invoice.objects.get(total=FEE_INVOICE_CENTS, kind=Invoice.Kind.INVOICE)
        assert (fee_invoice.status, fee_invoice.balance_due()) == (
            Invoice.Status.ISSUED,
            FEE_INVOICE_CENTS,
        )
        transfer = BankTransaction.objects.get(amount=FEE_INVOICE_CENTS - WIRE_FEE_CENTS)
        assert transfer.payment_id is None and not transfer.proposals.exists()


def test_the_grouped_case_as_the_engine_reads_it(reconciled: Demo) -> None:
    """Two same-customer invoices paid by one transfer that quotes both and adds them up.

    Args:
        reconciled: The demo, seeded, imported and reconciled.
    """
    with tenant_context(reconciled.tenant_id):
        # One 1:N auto proposal, applied as one payment that settles both invoices.
        expected = [
            (
                "1:N",
                "auto",
                "applied",
                0.9,
                {"date": 0.0, "name": 1.0, "amount": 1.0, "reference": 1.0},
                0,
                sorted(GROUP_CENTS),
                [sum(GROUP_CENTS)],
            )
        ]
        assert _proposals_for(GROUP_CENTS[0]) == expected
        assert _proposals_for(GROUP_CENTS[1]) == expected
        invoices = Invoice.objects.filter(total__in=GROUP_CENTS, kind=Invoice.Kind.INVOICE)
        assert {i.status for i in invoices} == {Invoice.Status.PAID}
        [payment] = {tx.payment for tx in BankTransaction.objects.filter(amount=sum(GROUP_CENTS))}
        assert payment.amount == sum(GROUP_CENTS)


def test_the_split_case_as_the_engine_reads_it(reconciled: Demo) -> None:
    """One invoice paid by two transfers that each quote it and add up to its total.

    Args:
        reconciled: The demo, seeded, imported and reconciled.
    """
    with tenant_context(reconciled.tenant_id):
        # One N:1 auto proposal over both transfers, applied as one payment per transfer.
        second = SPLIT_CENTS[0] - SPLIT_CENTS[1]
        assert _proposals_for(SPLIT_CENTS[0]) == [
            (
                "N:1",
                "auto",
                "applied",
                0.9,
                {"date": 0.0, "name": 1.0, "amount": 1.0, "reference": 1.0},
                0,
                [SPLIT_CENTS[0]],
                sorted([SPLIT_CENTS[1], second]),
            )
        ]
        invoice = Invoice.objects.get(total=SPLIT_CENTS[0], kind=Invoice.Kind.INVOICE)
        assert (invoice.status, invoice.balance_due()) == (Invoice.Status.PAID, 0)
        payments = BankTransaction.objects.filter(amount__in=[SPLIT_CENTS[1], second])
        assert sorted(tx.payment.amount for tx in payments) == sorted([SPLIT_CENTS[1], second])


def test_a_failure_leaves_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """When the import cannot be created, no user, tenant or email is left behind.

    Args:
        monkeypatch: Pytest monkeypatch fixture.
    """

    def boom(*args: object, **kwargs: object) -> None:
        """Fail like a broken storage would.

        Args:
            *args: Ignored positional arguments.
            **kwargs: Ignored keyword arguments.

        Raises:
            RuntimeError: Always.
        """
        raise RuntimeError("storage down")

    monkeypatch.setattr(seed, "create_import", boom)
    with pytest.raises(RuntimeError):
        seed_demo()
    assert not User.objects.exists()
    assert not Tenant.objects.exists()
    assert not EmailAddress.objects.exists()


@pytest.mark.isolation
def test_another_tenant_sees_none_of_the_demo(
    enqueued_import: MagicMock, django_capture_on_commit_callbacks: object
) -> None:
    """Invoices, accounts, imports and transactions of the demo are invisible to others.

    Args:
        enqueued_import: Mock standing in for the import task delay.
        django_capture_on_commit_callbacks: Fixture that runs on-commit callbacks.
    """
    enqueued_import.side_effect = import_statement
    with django_capture_on_commit_callbacks(execute=True):  # type: ignore[operator]
        demo = seed_demo()
    models = (Invoice, BankAccount, BankStatementImport, BankTransaction)
    with tenant_context(demo.tenant_id):
        assert all(model.objects.exists() for model in models)
    other = Tenant.objects.create(name="Other")
    with tenant_context(other.pk):
        assert not any(model.objects.exists() for model in models)
