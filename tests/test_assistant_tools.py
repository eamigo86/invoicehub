"""The invoice read tools of the assistant and the call_tool entry point."""

import json
import uuid
from collections.abc import Callable
from decimal import Decimal

import pytest
from django.core.exceptions import PermissionDenied

from assistant.tools import TOOLS, ToolError, call_tool
from billing.models import Customer, Invoice, TaxRate
from billing.services import DraftLine, issue_invoice, save_draft
from reconciliation.models import BankAccount
from tenancy.models import Tenant
from tenancy.permissions import Permission, Principal
from tests.test_overdue_invoices import ten_days_later  # noqa: F401
from tests.test_payments import issued_invoice, pay
from tests.test_reconciliation_apply import EXACT, due_invoice, propose
from tests.test_reconciliation_engine import make_tx

pytestmark = pytest.mark.django_db

FORBIDDEN_PROPERTIES = {
    "tenant_id",
    "tenant",
    "user_id",
    "user",
    "role",
    "principal",
    "token_id",
    "permissions",
}


def test_an_unknown_tool_is_refused(writer: Principal) -> None:
    """The message names the tool that does not exist.

    Args:
        writer: Principal allowed to write.
    """
    with pytest.raises(ToolError, match="Unknown tool nope."):
        call_tool(writer, "nope", {})


@pytest.mark.parametrize("field", ["tenant_id", "user_id", "role"])
def test_an_argument_naming_the_context_is_refused(writer: Principal, field: str) -> None:
    """Tenant, user and role come from the server, so the model cannot pass them.

    Args:
        writer: Principal allowed to write.
        field: Name of the context argument.
    """
    with pytest.raises(ToolError, match=field):
        call_tool(writer, "search_invoices", {field: "x"})


def test_a_bad_argument_is_reported_by_field(writer: Principal) -> None:
    """The message names each bad field and what is wrong with it.

    Args:
        writer: Principal allowed to write.
    """
    with pytest.raises(ToolError, match="limit: Input should be less than or equal to 50"):
        call_tool(writer, "search_invoices", {"limit": 51})
    with pytest.raises(ToolError, match="invoice_id: "):
        call_tool(writer, "get_invoice", {"invoice_id": "not-a-uuid"})


def test_search_matches_the_reference_and_the_customer_name(
    writer: Principal, customer: Customer
) -> None:
    """The text filter is case-insensitive and covers the reference and the customer name.

    Args:
        writer: Principal allowed to write.
        customer: Customer of the tenant.
    """
    invoice = issued_invoice(writer, customer)
    other = Customer.objects.create(name="Acme")
    issued_invoice(writer, other)
    by_reference = call_tool(writer, "search_invoices", {"query": invoice.reference.lower()})
    assert [row["id"] for row in by_reference["invoices"]] == [str(invoice.pk)]
    by_name = call_tool(writer, "search_invoices", {"query": "BOL"})
    assert [row["id"] for row in by_name["invoices"]] == [str(invoice.pk)]
    assert len(call_tool(writer, "search_invoices", {})["invoices"]) == 2


def test_search_filters_by_status_and_customer_and_limits_newest_first(
    writer: Principal, customer: Customer
) -> None:
    """Status and customer narrow the rows, and the limit keeps the newest ones.

    Args:
        writer: Principal allowed to write.
        customer: Customer of the tenant.
    """
    first = issued_invoice(writer, customer)
    second = issued_invoice(writer, customer)
    draft = save_draft(writer, Invoice(customer=customer), [DraftLine("Widget", Decimal(1), 100)])
    other = Customer.objects.create(name="Acme")
    elsewhere = issued_invoice(writer, other)
    drafts = call_tool(writer, "search_invoices", {"status": "draft"})
    assert [row["id"] for row in drafts["invoices"]] == [str(draft.pk)]
    mine = call_tool(writer, "search_invoices", {"customer_id": customer.pk})
    assert [row["id"] for row in mine["invoices"]] == [str(draft.pk), str(second.pk), str(first.pk)]
    newest = call_tool(writer, "search_invoices", {"limit": 2})
    assert [row["id"] for row in newest["invoices"]] == [str(elsewhere.pk), str(draft.pk)]
    with pytest.raises(ToolError, match="customer_id"):
        call_tool(writer, "search_invoices", {"customer_id": 0})


def test_a_summary_carries_ids_dates_and_cents(writer: Principal, customer: Customer) -> None:
    """The summary row has strings for ids and dates, and integer cents with the currency.

    Args:
        writer: Principal allowed to write.
        customer: Customer of the tenant.
    """
    invoice = issued_invoice(writer, customer, 1234)
    result = call_tool(writer, "search_invoices", {})
    assert result["invoices"] == [
        {
            "id": str(invoice.pk),
            "kind": "invoice",
            "status": "issued",
            "reference": invoice.reference,
            "customer": {"id": customer.pk, "name": "Bolt"},
            "currency": "USD",
            "issue_date": invoice.issue_date.isoformat() if invoice.issue_date else None,
            "due_date": invoice.due_date.isoformat() if invoice.due_date else None,
            "total_cents": 1234,
        }
    ]
    json.dumps(result)


def test_get_invoice_returns_the_detail_with_lines_taxes_and_balance(
    writer: Principal, customer: Customer
) -> None:
    """A taxed line shows its cents, its quantity without trailing zeros and its taxes.

    Args:
        writer: Principal allowed to write.
        customer: Customer of the tenant.
    """
    vat = TaxRate.objects.create(name="VAT", rate_bp=2000)
    draft = save_draft(
        writer,
        Invoice(customer=customer, notes="Thanks"),
        [DraftLine("Hours", Decimal("2.50"), 1000, tax_rates=(vat,))],
    )
    invoice = issue_invoice(writer, draft)
    pay(writer, [(invoice, 1000)])
    result = call_tool(writer, "get_invoice", {"invoice_id": str(invoice.pk)})
    json.dumps(result)
    assert result["subtotal_cents"] == 2500
    assert result["tax_total_cents"] == 500
    assert result["total_cents"] == 3000
    assert result["balance_due_cents"] == 2000
    assert result["notes"] == "Thanks"
    assert result["lines"] == [
        {
            "position": 1,
            "description": "Hours",
            "product_id": None,
            "quantity": "2.5",
            "unit_price_cents": 1000,
            "discount_bp": 0,
            "net_cents": 2500,
            "total_cents": 3000,
            "taxes": [{"name": "VAT", "rate_bp": 2000, "amount_cents": 500}],
        }
    ]


def test_get_invoice_of_an_unknown_id_is_not_found(writer: Principal) -> None:
    """A miss is a tool error the assistant can act on.

    Args:
        writer: Principal allowed to write.
    """
    with pytest.raises(ToolError, match="Invoice not found."):
        call_tool(writer, "get_invoice", {"invoice_id": str(uuid.uuid4())})


def test_list_overdue_returns_the_balance_and_age(
    writer: Principal,
    customer: Customer,
    ten_days_later: Callable[[], None],  # noqa: F811
) -> None:
    """Rows carry the balance still owed and the days since the due date.

    Args:
        writer: Principal allowed to write.
        customer: Customer of the tenant.
        ten_days_later: Moves the clock ten days ahead.
    """
    old = due_invoice(writer, customer, 1000, 1)
    due_invoice(writer, customer, 2000, 11)
    pay(writer, [(old, 400)])
    ten_days_later()
    result = call_tool(writer, "list_overdue", {})
    json.dumps(result)
    assert [(r["id"], r["balance_due_cents"], r["days_overdue"]) for r in result["invoices"]] == [
        (str(old.pk), 600, 9)
    ]
    assert result["invoices"][0]["total_cents"] == 1000
    older = call_tool(writer, "list_overdue", {"min_days": 10})
    assert older["invoices"] == []
    with pytest.raises(ToolError, match="min_days"):
        call_tool(writer, "list_overdue", {"min_days": 0})


def test_list_overdue_keeps_the_first_rows_up_to_the_limit(
    writer: Principal,
    customer: Customer,
    ten_days_later: Callable[[], None],  # noqa: F811
) -> None:
    """The oldest due dates come first and the limit cuts the rest.

    Args:
        writer: Principal allowed to write.
        customer: Customer of the tenant.
        ten_days_later: Moves the clock ten days ahead.
    """
    oldest = due_invoice(writer, customer, 1000, 0)
    due_invoice(writer, customer, 1000, 3)
    ten_days_later()
    result = call_tool(writer, "list_overdue", {"limit": 1})
    assert [r["id"] for r in result["invoices"]] == [str(oldest.pk)]


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        ("search_invoices", {}),
        ("get_invoice", {"invoice_id": str(uuid.uuid4())}),
        ("list_overdue", {}),
    ],
)
def test_the_read_tools_require_invoices_read(
    tenant: Tenant, name: str, arguments: dict[str, str]
) -> None:
    """A principal without invoices:read is refused with PermissionDenied.

    Args:
        tenant: Active tenant.
        name: Tool to call.
        arguments: Valid arguments of the tool.
    """
    blind = Principal(tenant.pk, frozenset({Permission.INVOICES_WRITE}))
    with pytest.raises(PermissionDenied):
        call_tool(blind, name, arguments)


@pytest.mark.parametrize("name", list(TOOLS))
def test_no_tool_accepts_the_request_context(name: str) -> None:
    """The schema of every tool forbids extra properties and never names tenant, user or role.

    Args:
        name: Name of the tool whose argument schema is inspected.
    """
    tool = TOOLS[name]
    schema = tool.arguments.model_json_schema()
    assert schema["additionalProperties"] is False
    assert FORBIDDEN_PROPERTIES.isdisjoint(schema.get("properties", {}))
    assert tool.name == name
    assert tool.description


def test_get_customer_returns_the_contact_and_the_address(writer: Principal) -> None:
    """The detail has the name, tax id, emails and the postal address.

    Args:
        writer: Principal allowed to write.
    """
    customer = Customer.objects.create(
        name="Acme",
        tax_id="12-3456789",
        emails=["ap@acme.test", "boss@acme.test"],
        address_line1="1 Main St",
        address_line2="Suite 2",
        city="Austin",
        state="TX",
        postal_code="78701",
    )
    result = call_tool(writer, "get_customer", {"customer_id": customer.pk})
    json.dumps(result)
    assert result == {
        "id": customer.pk,
        "name": "Acme",
        "tax_id": "12-3456789",
        "emails": ["ap@acme.test", "boss@acme.test"],
        "address": {
            "line1": "1 Main St",
            "line2": "Suite 2",
            "city": "Austin",
            "state": "TX",
            "postal_code": "78701",
            "country": "US",
        },
    }


def test_get_customer_of_an_unknown_id_is_not_found(writer: Principal) -> None:
    """A miss is a tool error the assistant can act on.

    Args:
        writer: Principal allowed to write.
    """
    with pytest.raises(ToolError, match="Customer not found."):
        call_tool(writer, "get_customer", {"customer_id": 999999})
    with pytest.raises(ToolError, match="customer_id"):
        call_tool(writer, "get_customer", {"customer_id": 0})


def test_explain_match_returns_the_score_breakdown_and_the_linked_rows(
    writer: Principal, customer: Customer, account: BankAccount
) -> None:
    """The result is structured data: engine numbers, bank rows in cents and invoice summaries.

    Args:
        writer: Principal allowed to write.
        customer: Customer of the tenant.
        account: Bank account of the transactions.
    """
    late = due_invoice(writer, customer, 600, 9)
    early = due_invoice(writer, customer, 400, 3)
    second = make_tx(account, 400, "INV late", "Bolt", tag="b")
    first = make_tx(account, 600, "INV early", "Bolt Inc", tag="a")
    proposal = propose("N:1", [second, first], [late, early], {**EXACT, "name": 0.5}, "suggested")
    result = call_tool(writer, "explain_match", {"proposal_id": str(proposal.pk)})
    json.dumps(result)
    assert result["id"] == str(proposal.pk)
    assert result["kind"] == "N:1"
    assert result["engine_status"] == "suggested"
    assert result["state"] == "pending"
    assert result["score"] == 0.9
    assert result["breakdown"] == {"reference": 1.0, "amount": 1.0, "name": 0.5, "date": 1.0}
    assert result["residual_cents"] == 0
    # Both rows share a value date, so the id breaks the tie.
    ordered = sorted([first, second], key=lambda tx: tx.pk)
    assert result["transactions"] == [
        {
            "id": str(tx.pk),
            "value_date": tx.value_date.isoformat(),
            "amount_cents": tx.amount,
            "currency": "USD",
            "description": tx.description,
            "payer": tx.payer,
        }
        for tx in ordered
    ]
    assert [row["id"] for row in result["invoices"]] == [str(early.pk), str(late.pk)]
    assert result["invoices"][0]["total_cents"] == 400
    assert result["invoices"][0]["customer"] == {"id": customer.pk, "name": "Bolt"}


def test_explain_match_of_an_unknown_id_is_not_found(writer: Principal) -> None:
    """A miss is a tool error the assistant can act on.

    Args:
        writer: Principal allowed to write.
    """
    with pytest.raises(ToolError, match="Match not found."):
        call_tool(writer, "explain_match", {"proposal_id": str(uuid.uuid4())})


def test_a_viewer_can_read_a_customer_and_explain_a_match(
    tenant: Tenant, writer: Principal, customer: Customer, account: BankAccount
) -> None:
    """Both tools need only invoices:read.

    Args:
        tenant: Active tenant.
        writer: Principal allowed to write.
        customer: Customer of the tenant.
        account: Bank account of the transaction.
    """
    invoice = due_invoice(writer, customer, 500, 3)
    proposal = propose("1:1", [make_tx(account, 500)], [invoice])
    viewer = Principal(tenant.pk, frozenset({Permission.INVOICES_READ}))
    assert call_tool(viewer, "get_customer", {"customer_id": customer.pk})["name"] == "Bolt"
    explained = call_tool(viewer, "explain_match", {"proposal_id": str(proposal.pk)})
    assert explained["id"] == str(proposal.pk)
