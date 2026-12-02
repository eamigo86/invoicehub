"""A token of one tenant never reaches another tenant through the MCP server, on any tool.

The cases run over both transports: stdio, with the token of the process, and Streamable HTTP,
with a Bearer token on each request.
"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

import pytest
from django.utils import timezone
from mcp_types import CallToolResult

from assistant.tools import TOOLS, call_tool
from billing.models import AuditEvent, Customer, Invoice, InvoiceLine, Reminder
from tenancy.context import tenant_context
from tenancy.models import Tenant
from tenancy.tokens import revoke_token
from tests.test_assistant_mcp import call, http_call, owner_of, post, text, token_for
from tests.test_payments import make_tenant
from tests.test_reconciliation_apply import due_invoice, propose
from tests.test_reconciliation_engine import make_tx
from tests.test_reconciliation_import import make_account

pytestmark = [pytest.mark.isolation, pytest.mark.django_db(transaction=True)]

WRITE_TOOLS = ("add_invoice_line", "create_draft_invoice", "draft_reminder")

Caller = Callable[[str, str, dict[str, Any]], CallToolResult]
"""Calls a tool with a plaintext token: token, tool name, arguments."""


@pytest.fixture(params=["stdio", "http"])
def transport(request: pytest.FixtureRequest) -> Caller:
    """Choose the transport a case calls the tools through.

    Args:
        request: Fixture request naming the transport.

    Returns:
        The caller of that transport.
    """
    callers: dict[str, Caller] = {"stdio": call, "http": http_call}
    return callers[request.param]


@dataclass(frozen=True)
class Data:
    """Rows of one tenant that every tool can be pointed at.

    Attributes:
        tenant: Tenant that owns the rows.
        customer_id: Customer with an overdue invoice.
        invoice_id: The overdue invoice, matched to a bank transaction.
        draft_id: A draft invoice of the customer.
        proposal_id: Match proposal that links the overdue invoice.
        secrets: Names, references and ids that must never reach another tenant.
    """

    tenant: Tenant
    customer_id: int
    invoice_id: str
    draft_id: str
    proposal_id: str
    secrets: tuple[str, ...]


ARGUMENTS: dict[str, Callable[[Data], dict[str, Any]]] = {
    "search_invoices": lambda d: {"query": "Beta"},
    "get_invoice": lambda d: {"invoice_id": d.invoice_id},
    "list_overdue": lambda d: {},
    "get_customer": lambda d: {"customer_id": d.customer_id},
    "explain_match": lambda d: {"proposal_id": d.proposal_id},
    "billed_totals": lambda d: {
        "issued_from": "2000-01-01",
        "issued_to": "2100-12-31",
        "customer_id": d.customer_id,
    },
    "payment_behavior": lambda d: {"customer_id": d.customer_id},
    "create_draft_invoice": lambda d: {"customer_id": d.customer_id},
    "add_invoice_line": lambda d: {
        "invoice_id": d.draft_id,
        "description": "x",
        "quantity": "1",
        "unit_price_cents": 1,
    },
    "draft_reminder": lambda d: {
        "invoice_id": d.invoice_id,
        "tone": "firm",
        "subject": "s",
        "body": "b",
    },
}
"""Arguments that point each tool at the rows of a tenant; every tool needs an entry."""


@pytest.fixture
def beta(monkeypatch: pytest.MonkeyPatch) -> Data:
    """Create tenant B with rows for every tool, then move the clock so its invoice is overdue.

    Args:
        monkeypatch: Fixture that moves the clock.

    Returns:
        The rows of B.
    """
    tenant = make_tenant()
    with tenant_context(tenant.pk):
        customer = Customer.objects.create(name="Beta Secret Corp")
        invoice = due_invoice(owner_of(tenant), customer, 1000, 0)
        proposal = propose("1:1", [make_tx(make_account(), 1000)], [invoice])
        draft = call_tool(owner_of(tenant), "create_draft_invoice", {"customer_id": customer.pk})
    later = timezone.now() + timedelta(days=5)
    monkeypatch.setattr("billing.services.timezone.now", lambda: later)
    return Data(
        tenant,
        customer.pk,
        str(invoice.pk),
        draft["id"],
        str(proposal.pk),
        (customer.name, invoice.reference, str(invoice.pk), draft["id"], str(proposal.pk)),
    )


def state_of(tenant: Tenant) -> tuple[int, int, int, int]:
    """Count the rows the write tools can add to a tenant.

    Args:
        tenant: Tenant to count.

    Returns:
        The number of invoices, lines, reminders and audit events of the tenant.
    """
    with tenant_context(tenant.pk):
        return (
            Invoice.objects.count(),
            InvoiceLine.objects.count(),
            Reminder.objects.count(),
            AuditEvent.objects.count(),
        )


def test_every_tool_has_arguments_pointing_at_another_tenant() -> None:
    """A tool added to the registry without an entry here fails, so it gets its MCP cases."""
    assert sorted(ARGUMENTS) == sorted(TOOLS)


@pytest.mark.parametrize("name", sorted(TOOLS))
def test_a_token_of_a_never_reaches_the_rows_of_b(name: str, beta: Data, transport: Caller) -> None:
    """A token of A, read and write, gets nothing of B and changes nothing, while B's does.

    Args:
        name: Tool to call.
        beta: Rows of B.
        transport: Transport of the calls.
    """
    a = make_tenant()
    arguments = ARGUMENTS[name](beta)
    before = state_of(beta.tenant)
    answer = text(transport(token_for(a, "invoices:read", "invoices:write"), name, arguments))
    assert [secret for secret in beta.secrets if secret in answer] == []
    assert state_of(beta.tenant) == before
    assert state_of(a) == (0, 0, 0, 0)
    own = transport(token_for(beta.tenant, "invoices:read", "invoices:write"), name, arguments)
    assert not own.is_error
    assert any(secret in text(own) for secret in beta.secrets)


@pytest.mark.parametrize("name", sorted(TOOLS))
def test_a_revoked_or_unknown_token_is_refused_on_every_stdio_tool(name: str, beta: Data) -> None:
    """Over stdio, a revoked token of B and an unknown token get one refusal and nothing of B.

    Args:
        name: Tool to call.
        beta: Rows of B.
    """
    revoked = token_for(beta.tenant, "invoices:read", "invoices:write")
    revoke_token(owner_of(beta.tenant), beta.tenant.api_tokens.get().pk)
    before = state_of(beta.tenant)
    for token in (revoked, "ih_unknown", ""):
        result = call(token, name, ARGUMENTS[name](beta))
        assert result.is_error
        assert text(result) == "The API token is missing, unknown or revoked."
    assert state_of(beta.tenant) == before


@pytest.mark.parametrize(
    ("scopes", "name"),
    [(("reconciliation:write",), name) for name in sorted(TOOLS)]
    + [(("invoices:read",), name) for name in WRITE_TOOLS],
)
def test_a_token_cannot_call_a_tool_beyond_its_scopes(
    scopes: tuple[str, ...], name: str, beta: Data, transport: Caller
) -> None:
    """Without invoices:read no tool runs, and a read-only token cannot use the write tools.

    The refusal is the same whatever the rows, so it tells the token nothing.

    Args:
        scopes: Scopes of the token, all of its own tenant.
        name: Tool to call.
        beta: Rows of the token tenant.
        transport: Transport of the call.
    """
    before = state_of(beta.tenant)
    result = transport(token_for(beta.tenant, *scopes), name, ARGUMENTS[name](beta))
    assert result.is_error
    assert text(result) == "You are not allowed to do this."
    assert state_of(beta.tenant) == before


def test_http_refuses_a_revoked_unknown_or_missing_token(beta: Data) -> None:
    """Over HTTP a request without an active token gets a 401 that holds no data of B.

    Args:
        beta: Rows of B, whose token is revoked.
    """
    revoked = token_for(beta.tenant, "invoices:read", "invoices:write")
    revoke_token(owner_of(beta.tenant), beta.tenant.api_tokens.get().pk)
    before = state_of(beta.tenant)
    for headers, challenge in (
        ({"Authorization": f"Bearer {revoked}"}, 'Bearer error="invalid_token"'),
        ({"Authorization": "Bearer ih_unknown"}, 'Bearer error="invalid_token"'),
        ({}, "Bearer"),
    ):
        response = post(headers)
        assert response.status_code == 401
        assert response.headers["WWW-Authenticate"] == challenge
        assert response.json() == {"detail": "An active API token is required."}
    assert state_of(beta.tenant) == before
