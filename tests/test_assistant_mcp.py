"""The MCP server exposes the assistant tools to an API token, over stdio and HTTP."""

import json
import os
import sys
import uuid
from typing import Any
from urllib.parse import quote

import anyio
import httpx2
import pytest
from django.conf import settings
from django.core.management import CommandError, call_command
from django.db import connection
from mcp import Client, StdioServerParameters
from mcp.client.streamable_http import streamable_http_client
from mcp_types import CallToolResult, ListToolsResult
from starlette.testclient import TestClient

from assistant.mcp_server import TOKEN_ENV, build_server, http_app
from assistant.tools import TOOLS
from billing.models import AuditEvent, Customer, Invoice
from tenancy.context import tenant_context
from tenancy.models import ApiToken, Tenant
from tenancy.permissions import Permission, Principal
from tenancy.tokens import issue_token
from tests.test_payments import issued_invoice, make_tenant

pytestmark = pytest.mark.django_db(transaction=True)


def owner_of(tenant: Tenant) -> Principal:
    """Build a principal holding every permission in a tenant.

    Args:
        tenant: Tenant the principal acts in.

    Returns:
        The principal.
    """
    return Principal(tenant.pk, frozenset(Permission))


def token_for(tenant: Tenant, *scopes: str) -> str:
    """Issue an API token of a tenant.

    Args:
        tenant: Tenant the token belongs to.
        *scopes: Scopes to grant.

    Returns:
        The plaintext token.
    """
    _, plaintext = issue_token(owner_of(tenant), "mcp", list(scopes))
    return plaintext


def list_tools(token: str) -> ListToolsResult:
    """List the tools of the stdio server of a token through an in-process client.

    Args:
        token: Plaintext token the server was started with.

    Returns:
        The tools listing.
    """

    async def main() -> ListToolsResult:
        """Connect and list.

        Returns:
            The tools listing.
        """
        async with Client(build_server(token)) as client:
            return await client.list_tools()

    return anyio.run(main)


def call(token: str, name: str, arguments: dict[str, Any]) -> CallToolResult:
    """Call a tool of the stdio server of a token through an in-process client.

    Args:
        token: Plaintext token the server was started with.
        name: Name of the tool.
        arguments: Arguments of the call.

    Returns:
        The tool result.
    """

    async def main() -> CallToolResult:
        """Connect and call.

        Returns:
            The tool result.
        """
        async with Client(build_server(token)) as client:
            return await client.call_tool(name, arguments)

    return anyio.run(main)


ORIGIN = "http://127.0.0.1:8000"
"""Origin of the in-process HTTP clients; a loopback host passes DNS rebinding protection."""


def http_call(token: str, name: str, arguments: dict[str, Any]) -> CallToolResult:
    """Call a tool of the Streamable HTTP app with a Bearer token, in process.

    Args:
        token: Plaintext token sent in the Authorization header.
        name: Name of the tool.
        arguments: Arguments of the call.

    Returns:
        The tool result.
    """

    async def main() -> CallToolResult:
        """Start the app, connect over HTTP and call.

        Returns:
            The tool result.
        """
        app = http_app()
        headers = {"Authorization": f"Bearer {token}"}
        async with (
            app.router.lifespan_context(app),
            httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), headers=headers) as http,
            Client(streamable_http_client(f"{ORIGIN}/mcp", http_client=http)) as client,
        ):
            return await client.call_tool(name, arguments)

    return anyio.run(main)


def post(headers: dict[str, str]) -> httpx2.Response:
    """Send one raw initialize request to the HTTP app.

    Args:
        headers: Extra headers of the request, such as Authorization.

    Returns:
        The HTTP response.
    """
    initialize = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "test", "version": "1"},
        },
    }
    with TestClient(http_app(), base_url=ORIGIN) as client:
        return client.post(
            "/mcp",
            json=initialize,
            headers={"Accept": "application/json, text/event-stream", **headers},
        )


def text(result: CallToolResult) -> str:
    """Read the text of a tool result.

    Args:
        result: Tool result with one text block.

    Returns:
        The text.
    """
    [block] = result.content
    assert block.type == "text"
    return block.text


def test_the_server_lists_every_assistant_tool_with_its_argument_schema() -> None:
    """The listing is the tool registry: same names, descriptions and argument schemas."""
    listing = list_tools(token_for(make_tenant(), "invoices:read"))
    assert {tool.name: (tool.description, tool.input_schema) for tool in listing.tools} == {
        name: (tool.description, tool.arguments.model_json_schema()) for name, tool in TOOLS.items()
    }


def test_a_call_runs_the_tool_in_the_tenant_of_the_token() -> None:
    """A read tool answers with the JSON result of the tool for the token tenant."""
    tenant = make_tenant()
    with tenant_context(tenant.pk):
        invoice = issued_invoice(owner_of(tenant), Customer.objects.create(name="Acme"))
    result = call(
        token_for(tenant, "invoices:read"), "get_invoice", {"invoice_id": str(invoice.pk)}
    )
    assert not result.is_error
    found = json.loads(text(result))
    assert (found["id"], found["customer"]["name"]) == (str(invoice.pk), "Acme")


def test_a_write_is_audited_as_the_assistant_for_the_token() -> None:
    """A draft made over MCP belongs to the token tenant and is audited as ai with the token."""
    tenant = make_tenant()
    with tenant_context(tenant.pk):
        customer = Customer.objects.create(name="Acme")
    token = token_for(tenant, "invoices:read", "invoices:write")
    result = call(token, "create_draft_invoice", {"customer_id": customer.pk})
    assert not result.is_error
    with tenant_context(tenant.pk):
        draft = Invoice.objects.get()
        event = AuditEvent.objects.get()
    assert str(draft.pk) == json.loads(text(result))["id"]
    assert (event.actor_kind, event.actor_token_id, event.actor_user_id) == (
        AuditEvent.ActorKind.AI,
        ApiToken.objects.get().pk,
        None,
    )


def test_a_tool_error_is_an_error_result_with_its_message() -> None:
    """The message of a refused call reaches the client as an error result."""
    token = token_for(make_tenant(), "invoices:read")
    result = call(token, "get_invoice", {"invoice_id": str(uuid.uuid4())})
    assert result.is_error
    assert text(result) == "Invoice not found."


def test_the_command_refuses_to_start_without_an_active_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A missing or unknown token stops the command before it serves anything.

    Args:
        monkeypatch: Fixture that sets the environment and replaces the server loop.
    """
    served: list[str] = []
    monkeypatch.setattr("assistant.mcp_server.serve_stdio", served.append)
    monkeypatch.delenv(TOKEN_ENV, raising=False)
    with pytest.raises(CommandError, match=TOKEN_ENV):
        call_command("mcp_server")
    monkeypatch.setenv(TOKEN_ENV, "ih_unknown")
    with pytest.raises(CommandError, match=TOKEN_ENV):
        call_command("mcp_server")
    assert served == []


def test_the_command_serves_stdio_with_the_token_of_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An active token in the environment starts the stdio server with that token.

    Args:
        monkeypatch: Fixture that sets the environment and replaces the server loop.
    """
    served: list[str] = []
    monkeypatch.setattr("assistant.mcp_server.serve_stdio", served.append)
    token = token_for(make_tenant(), "invoices:read")
    monkeypatch.setenv(TOKEN_ENV, token)
    call_command("mcp_server")
    assert served == [token]


def test_the_command_speaks_mcp_on_standard_input_and_output() -> None:
    """The real command, run as a subprocess the way Claude Desktop runs it, serves over stdio."""
    tenant = make_tenant()
    with tenant_context(tenant.pk):
        customer = Customer.objects.create(name="Acme")
    db = connection.settings_dict
    url = f"postgres://{quote(db['USER'])}:{quote(db['PASSWORD'])}@{db['HOST']}:{db['PORT']}"
    env = {
        **os.environ,
        "DATABASE_URL": f"{url}/{db['NAME']}",
        TOKEN_ENV: token_for(tenant, "invoices:read"),
    }
    server = StdioServerParameters(
        command=sys.executable, args=["manage.py", "mcp_server"], cwd=settings.BASE_DIR, env=env
    )

    async def main() -> tuple[int, CallToolResult]:
        """Launch the command, list the tools and read the customer.

        Returns:
            The number of tools listed and the result of the call.
        """
        with anyio.fail_after(60):
            async with Client(server) as client:
                listing = await client.list_tools()
                result = await client.call_tool("get_customer", {"customer_id": customer.pk})
                return len(listing.tools), result

    count, result = anyio.run(main)
    assert count == len(TOOLS)
    assert json.loads(text(result))["name"] == "Acme"


def test_http_runs_a_tool_for_the_bearer_token() -> None:
    """Over HTTP the tool runs for the tenant of the token in the Authorization header."""
    tenant = make_tenant()
    with tenant_context(tenant.pk):
        invoice = issued_invoice(owner_of(tenant), Customer.objects.create(name="Acme"))
    result = http_call(
        token_for(tenant, "invoices:read"), "get_invoice", {"invoice_id": str(invoice.pk)}
    )
    assert not result.is_error
    assert json.loads(text(result))["id"] == str(invoice.pk)


def test_http_shares_the_per_token_rate_limit_of_graphql(settings: Any) -> None:
    """A token over the GraphQL limit gets 429 with Retry-After, and other tokens do not.

    Args:
        settings: Fixture that lowers the limit.
    """
    settings.GRAPHQL_RATE_LIMIT_PER_MINUTE = 1
    tenant = make_tenant()
    first, second = token_for(tenant, "invoices:read"), token_for(tenant, "invoices:read")
    assert post({"Authorization": f"Bearer {first}"}).status_code == 200
    limited = post({"Authorization": f"Bearer {first}"})
    assert limited.status_code == 429
    assert limited.json() == {"detail": "Rate limit exceeded."}
    assert 1 <= int(limited.headers["Retry-After"]) <= 60
    assert post({"Authorization": f"Bearer {second}"}).status_code == 200


def test_the_command_serves_http_on_the_given_host_and_port(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The http transport needs no token in the environment: each request brings its own.

    Args:
        monkeypatch: Fixture that clears the environment and replaces the server.
    """
    served: list[tuple[str, int]] = []
    monkeypatch.setattr("assistant.mcp_server.serve_http", lambda *a: served.append(a))
    monkeypatch.delenv(TOKEN_ENV, raising=False)
    call_command("mcp_server", "--transport", "http", "--host", "0.0.0.0", "--port", "8001")
    assert served == [("0.0.0.0", 8001)]
