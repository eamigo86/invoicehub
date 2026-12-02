"""Assistant tools never act across tenants, whatever the principal holds."""

from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from django.core.exceptions import PermissionDenied
from django.utils import timezone

from assistant.explanations import explain_ambiguous_match
from assistant.llm import OpenRouterClient
from assistant.models import LLMCall
from assistant.suggestions import suggest_for_line
from assistant.tools import ToolError, call_tool
from billing.models import AuditEvent, Customer, Invoice, Product, Reminder, TaxRate
from billing.services import DraftLine, save_draft
from tenancy.context import tenant_context
from tenancy.models import Tenant
from tenancy.permissions import Permission, Principal
from tests.conftest import active_without_transaction
from tests.test_assistant_explanations import FakeClient, ambiguous
from tests.test_assistant_llm import FakeTransport, reply
from tests.test_assistant_suggestions import FakeClient as SuggestionClient
from tests.test_payments import issued_invoice, make_tenant, pay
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


def test_b_does_not_add_up_the_invoices_of_a(tenants: tuple[Tenant, Tenant]) -> None:
    """Under B, billed_totals has no row of A, even for A's customer id, while A has its row.

    Args:
        tenants: Tenants A and B.
    """
    a, b = tenants
    period = {"issued_from": "2000-01-01", "issued_to": "2100-12-31"}
    with tenant_context(a.pk):
        customer = Customer.objects.create(name="Acme")
        invoice = issued_invoice(owner_of(a), customer)
        found = call_tool(owner_of(a), "billed_totals", period)
        assert [row["references"] for row in found["totals"]] == [[invoice.reference]]
    with tenant_context(b.pk):
        assert call_tool(owner_of(b), "billed_totals", period)["totals"] == []
        mine = call_tool(owner_of(b), "billed_totals", {**period, "customer_id": customer.pk})
        assert mine["totals"] == []


def test_b_does_not_see_how_the_customers_of_a_pay(tenants: tuple[Tenant, Tenant]) -> None:
    """Under B, payment_behavior has no row of A, even for A's customer id, while A has its row.

    Args:
        tenants: Tenants A and B.
    """
    a, b = tenants
    with tenant_context(a.pk):
        customer = Customer.objects.create(name="Acme")
        invoice = issued_invoice(owner_of(a), customer)
        pay(owner_of(a), [(invoice, invoice.total)])
        found = call_tool(owner_of(a), "payment_behavior", {})
        assert [row["customer"]["name"] for row in found["customers"]] == ["Acme"]
    with tenant_context(b.pk):
        assert call_tool(owner_of(b), "payment_behavior", {}) == {"customers": []}
        mine = call_tool(owner_of(b), "payment_behavior", {"customer_id": customer.pk})
        assert mine == {"customers": []}


LINE = {"description": "x", "quantity": "1", "unit_price_cents": 1}


def test_b_cannot_create_a_draft_for_a_customer_of_a(tenants: tuple[Tenant, Tenant]) -> None:
    """Under B, create_draft_invoice for A's customer is not found and writes nothing.

    Args:
        tenants: Tenants A and B.
    """
    a, b = tenants
    with tenant_context(a.pk):
        customer = Customer.objects.create(name="Acme")
    with tenant_context(b.pk), pytest.raises(ToolError, match="Customer not found."):
        call_tool(owner_of(b), "create_draft_invoice", {"customer_id": customer.pk})
    for tenant in tenants:
        with tenant_context(tenant.pk):
            assert not Invoice.objects.exists()
            assert not AuditEvent.objects.exists()


def test_b_cannot_add_a_line_to_a_draft_of_a(tenants: tuple[Tenant, Tenant]) -> None:
    """Under B, add_invoice_line on A's draft is not found and leaves the draft as it was.

    Args:
        tenants: Tenants A and B.
    """
    a, b = tenants
    with tenant_context(a.pk):
        customer = Customer.objects.create(name="Acme")
        draft = save_draft(
            owner_of(a), Invoice(customer=customer), [DraftLine("Widget", Decimal(1), 100)]
        )
        events = AuditEvent.objects.count()
    with tenant_context(b.pk), pytest.raises(ToolError, match="Invoice not found."):
        call_tool(owner_of(b), "add_invoice_line", {"invoice_id": str(draft.pk), **LINE})
    with tenant_context(a.pk):
        assert draft.lines.count() == 1
        assert AuditEvent.objects.count() == events


def test_b_cannot_use_the_tax_rate_or_product_of_a(tenants: tuple[Tenant, Tenant]) -> None:
    """Under B, a line naming A's tax rate or product is refused on a new and an existing draft.

    Args:
        tenants: Tenants A and B.
    """
    a, b = tenants
    with tenant_context(a.pk):
        rate = TaxRate.objects.create(name="VAT", rate_bp=2000)
        product = Product.objects.create(name="Widget", unit_price=100)
    with tenant_context(b.pk):
        customer = Customer.objects.create(name="Beta")
        draft = save_draft(
            owner_of(b), Invoice(customer=customer), [DraftLine("Widget", Decimal(1), 100)]
        )
        for extra, message in (
            ({"tax_rate_ids": [rate.pk]}, "Tax rate not found."),
            ({"product_id": product.pk}, "Product not found."),
        ):
            with pytest.raises(ToolError, match=message):
                call_tool(
                    owner_of(b),
                    "create_draft_invoice",
                    {"customer_id": customer.pk, "lines": [{**LINE, **extra}]},
                )
            with pytest.raises(ToolError, match=message):
                call_tool(
                    owner_of(b), "add_invoice_line", {"invoice_id": str(draft.pk), **LINE, **extra}
                )
        assert Invoice.objects.get().pk == draft.pk
        assert draft.lines.count() == 1


def test_b_is_never_suggested_the_product_or_rate_of_a(tenants: tuple[Tenant, Tenant]) -> None:
    """Under B, a model answering A's ids gets nothing and B's catalogue never names A's rows.

    Args:
        tenants: Tenants A and B.
    """
    a, b = tenants
    with tenant_context(a.pk):
        a_rate = TaxRate.objects.create(name="Alpha levy", rate_bp=2000)
        a_product = Product.objects.create(name="Alpha gizmo", unit_price=100)
    with tenant_context(b.pk):
        b_rate = TaxRate.objects.create(name="Beta levy", rate_bp=500)
        b_product = Product.objects.create(name="Beta gizmo", unit_price=100)
    with active_without_transaction(b.pk):
        foreign = SuggestionClient({"product_id": a_product.pk, "tax_rate_ids": [a_rate.pk]})
        assert suggest_for_line(owner_of(b), "a gizmo", foreign) is None
        sent = foreign.messages[1]["content"]
        assert "Alpha" not in sent and "Beta gizmo" in sent and "Beta levy" in sent
        mixed = SuggestionClient(
            {"product_id": a_product.pk, "tax_rate_ids": [a_rate.pk, b_rate.pk]}
        )
        result = suggest_for_line(owner_of(b), "a gizmo", mixed)
        assert result is not None and result.product is None
        assert result.tax_rates == (b_rate,)
        own = SuggestionClient({"product_id": b_product.pk})
        result = suggest_for_line(owner_of(b), "a gizmo", own)
        assert result is not None and result.product == b_product


def test_b_cannot_draft_a_reminder_for_an_invoice_of_a(
    tenants: tuple[Tenant, Tenant], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under B, draft_reminder for A's overdue invoice is not found and stores nothing.

    Args:
        tenants: Tenants A and B.
        monkeypatch: Fixture that moves the clock.
    """
    a, b = tenants
    with tenant_context(a.pk):
        invoice = due_invoice(owner_of(a), Customer.objects.create(name="Acme"), 1000, 0)
    later = timezone.now() + timedelta(days=5)
    monkeypatch.setattr("billing.services.timezone.now", lambda: later)
    draft = {"invoice_id": str(invoice.pk), "tone": "firm", "subject": "s", "body": "b"}
    with tenant_context(b.pk), pytest.raises(ToolError, match="Invoice not found."):
        call_tool(owner_of(b), "draft_reminder", draft)
    with tenant_context(a.pk):
        assert call_tool(owner_of(a), "draft_reminder", draft)["invoice"]["id"] == str(invoice.pk)
    with tenant_context(b.pk):
        assert not Reminder.objects.exists()
        assert not AuditEvent.objects.filter(action="reminder.drafted").exists()


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        ("search_invoices", {}),
        ("get_invoice", {"invoice_id": "00000000-0000-0000-0000-000000000000"}),
        ("list_overdue", {}),
        ("get_customer", {"customer_id": 1}),
        ("explain_match", {"proposal_id": "00000000-0000-0000-0000-000000000000"}),
        ("create_draft_invoice", {"customer_id": 1}),
        ("add_invoice_line", {"invoice_id": "00000000-0000-0000-0000-000000000000", **LINE}),
        (
            "draft_reminder",
            {
                "invoice_id": "00000000-0000-0000-0000-000000000000",
                "tone": "firm",
                "subject": "s",
                "body": "b",
            },
        ),
    ],
)
def test_a_principal_of_a_is_refused_while_b_is_current(
    tenants: tuple[Tenant, Tenant], name: str, arguments: dict[str, object]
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


@pytest.fixture(autouse=False)
def key(settings: Any) -> None:
    """Give the client an obviously fake key.

    Args:
        settings: pytest-django settings fixture.
    """
    settings.OPENROUTER_API_KEY = "test-key-not-real"


@pytest.mark.usefixtures("key")
def test_b_does_not_see_the_model_usage_of_a(tenants: tuple[Tenant, Tenant]) -> None:
    """Usage recorded by A's client is visible under A and invisible under B.

    Args:
        tenants: Tenants A and B.
    """
    a, b = tenants
    transport = FakeTransport(reply(content="hi"))
    with active_without_transaction(a.pk):
        OpenRouterClient(owner_of(a), transport).run_tools(
            [], [], model="vendor/m", use_case=LLMCall.UseCase.QUESTION
        )
        assert LLMCall.objects.count() == 1
    with active_without_transaction(b.pk):
        assert not LLMCall.objects.exists()


@pytest.mark.usefixtures("key")
def test_a_client_of_a_is_refused_while_b_is_current(tenants: tuple[Tenant, Tenant]) -> None:
    """A client of A used under B sends nothing and records nothing in either tenant.

    Args:
        tenants: Tenants A and B.
    """
    a, b = tenants
    transport = FakeTransport()
    client = OpenRouterClient(owner_of(a), transport)
    with active_without_transaction(b.pk), pytest.raises(PermissionDenied):
        client.run_tools([], [], model="vendor/m", use_case=LLMCall.UseCase.QUESTION)
    assert transport.calls == []
    for tenant in tenants:
        with tenant_context(tenant.pk):
            assert not LLMCall.objects.exists()


def test_b_cannot_have_the_assistant_explain_a_match_of_a(tenants: tuple[Tenant, Tenant]) -> None:
    """Under B, A's ambiguous proposal is not found: no model call and no audit event.

    Args:
        tenants: Tenants A and B.
    """
    a, b = tenants
    with tenant_context(a.pk):
        invoice = due_invoice(owner_of(a), Customer.objects.create(name="Acme"), 1000, 3)
        tx = make_tx(make_account(), 1000)
        proposal = ambiguous([tx], [invoice])
    client = FakeClient()
    with (
        active_without_transaction(b.pk),
        pytest.raises(ToolError, match="Only an ambiguous match can be explained."),
    ):
        explain_ambiguous_match(owner_of(b), proposal.pk, client)
    assert client.calls == 0
    with tenant_context(a.pk):
        assert explain_ambiguous_match(owner_of(a), proposal.pk, FakeClient())
    for tenant in tenants:
        with tenant_context(tenant.pk):
            expected = int(tenant == a)
            events = AuditEvent.objects.filter(action="reconciliation.proposal_explained")
            assert events.count() == expected
