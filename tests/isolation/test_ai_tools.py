"""Assistant tools never act across tenants, whatever the principal holds."""

from datetime import timedelta

import pytest
from django.core.exceptions import PermissionDenied
from django.utils import timezone

from assistant.tools import ToolError, call_tool
from billing.models import Customer
from tenancy.context import tenant_context
from tenancy.models import Tenant
from tenancy.permissions import Permission, Principal
from tests.test_payments import issued_invoice, make_tenant
from tests.test_reconciliation_apply import due_invoice, propose
from tests.test_reconciliation_engine import make_tx
from tests.test_reconciliation_import import make_account

pytestmark = [pytest.mark.isolation, pytest.mark.django_db]


def owner_of(tenant: Tenant) -> Principal:
    """Build a principal holding every permission in a tenant.

    Args:
        tenant: Tenant the principal acts in.

    Returns:
        The principal.
    """
    return Principal(tenant.pk, frozenset(Permission))


@pytest.fixture
def tenants() -> tuple[Tenant, Tenant]:
    """Create two tenants with complete issuer details.

    Returns:
        Tenants A and B.
    """
    return make_tenant(), make_tenant()


def test_b_does_not_search_the_invoices_of_a(tenants: tuple[Tenant, Tenant]) -> None:
    """Under B, search_invoices finds none of A's invoices, while under A it finds them.

    Args:
        tenants: Tenants A and B.
    """
    a, b = tenants
    with tenant_context(a.pk):
        invoice = issued_invoice(owner_of(a), Customer.objects.create(name="Acme"))
        found = call_tool(owner_of(a), "search_invoices", {"query": "acme"})
        assert [row["id"] for row in found["invoices"]] == [str(invoice.pk)]
    with tenant_context(b.pk):
        assert call_tool(owner_of(b), "search_invoices", {"query": "acme"}) == {"invoices": []}
        assert call_tool(owner_of(b), "search_invoices", {}) == {"invoices": []}


def test_b_does_not_list_the_overdue_invoices_of_a(
    tenants: tuple[Tenant, Tenant], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under B, list_overdue returns none of A's invoices, while under A it returns them.

    Args:
        tenants: Tenants A and B.
        monkeypatch: Fixture that moves the clock.
    """
    a, b = tenants
    with tenant_context(a.pk):
        invoice = due_invoice(owner_of(a), Customer.objects.create(name="Acme"), 1000, 0)
    later = timezone.now() + timedelta(days=5)
    monkeypatch.setattr("billing.services.timezone.now", lambda: later)
    with tenant_context(a.pk):
        found = call_tool(owner_of(a), "list_overdue", {})
        assert [row["id"] for row in found["invoices"]] == [str(invoice.pk)]
    with tenant_context(b.pk):
        assert call_tool(owner_of(b), "list_overdue", {}) == {"invoices": []}


def test_b_cannot_read_an_invoice_of_a(tenants: tuple[Tenant, Tenant]) -> None:
    """Under B, get_invoice of A's id is not found, while under A it is read.

    Args:
        tenants: Tenants A and B.
    """
    a, b = tenants
    with tenant_context(a.pk):
        invoice = issued_invoice(owner_of(a), Customer.objects.create(name="Acme"))
        assert call_tool(owner_of(a), "get_invoice", {"invoice_id": str(invoice.pk)})["id"] == str(
            invoice.pk
        )
    with tenant_context(b.pk), pytest.raises(ToolError, match="Invoice not found."):
        call_tool(owner_of(b), "get_invoice", {"invoice_id": str(invoice.pk)})


def test_b_cannot_read_a_customer_of_a(tenants: tuple[Tenant, Tenant]) -> None:
    """Under B, get_customer of A's id is not found, while under A it is read.

    Args:
        tenants: Tenants A and B.
    """
    a, b = tenants
    with tenant_context(a.pk):
        customer = Customer.objects.create(name="Acme")
        found = call_tool(owner_of(a), "get_customer", {"customer_id": customer.pk})
        assert found["name"] == "Acme"
    with tenant_context(b.pk), pytest.raises(ToolError, match="Customer not found."):
        call_tool(owner_of(b), "get_customer", {"customer_id": customer.pk})


def test_b_cannot_explain_a_match_of_a(tenants: tuple[Tenant, Tenant]) -> None:
    """Under B, explain_match of A's proposal is not found, while under A it is explained.

    Args:
        tenants: Tenants A and B.
    """
    a, b = tenants
    with tenant_context(a.pk):
        invoice = issued_invoice(owner_of(a), Customer.objects.create(name="Acme"))
        proposal = propose("1:1", [make_tx(make_account(), 1000)], [invoice])
        found = call_tool(owner_of(a), "explain_match", {"proposal_id": str(proposal.pk)})
        assert found["id"] == str(proposal.pk)
    with tenant_context(b.pk), pytest.raises(ToolError, match="Match not found."):
        call_tool(owner_of(b), "explain_match", {"proposal_id": str(proposal.pk)})


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        ("search_invoices", {}),
        ("get_invoice", {"invoice_id": "00000000-0000-0000-0000-000000000000"}),
        ("list_overdue", {}),
        ("get_customer", {"customer_id": 1}),
        ("explain_match", {"proposal_id": "00000000-0000-0000-0000-000000000000"}),
    ],
)
def test_a_principal_of_a_is_refused_while_b_is_current(
    tenants: tuple[Tenant, Tenant], name: str, arguments: dict[str, str]
) -> None:
    """A principal of A cannot call any tool while B is the current tenant.

    Args:
        tenants: Tenants A and B.
        name: Tool to call.
        arguments: Valid arguments of the tool.
    """
    a, b = tenants
    with tenant_context(b.pk), pytest.raises(PermissionDenied):
        call_tool(owner_of(a), name, arguments)
