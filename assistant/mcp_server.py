"""The MCP server: the assistant tools for external agents, authenticated by API tokens.

Every call authenticates its token again, so a revoked token stops working on its next call. The
tenant of the token is active for the whole call and the tool runs through call_tool with the
principal of the token, so Row-Level Security, the permission service and the audit log apply
as they do in the app. Tenant and user never come from the tool arguments.
"""

import json
from typing import Any

import anyio
from django.core.exceptions import PermissionDenied
from django.core.serializers.json import DjangoJSONEncoder
from django.db import close_old_connections
from mcp.server import Server, ServerRequestContext
from mcp.server.stdio import stdio_server
from mcp_types import (
    CallToolRequestParams,
    CallToolResult,
    ListToolsResult,
    PaginatedRequestParams,
    TextContent,
    Tool,
)

from assistant.tools import TOOLS, ToolError, call_tool
from tenancy.context import tenant_context
from tenancy.permissions import Principal
from tenancy.tokens import authenticate_token

TOKEN_ENV = "INVOICEHUB_API_TOKEN"
"""Environment variable that holds the API token of the stdio server."""


def run_tool(raw_token: str, name: str, arguments: dict[str, Any]) -> str:
    """Run a tool for the principal of an API token, with the token tenant active.

    It uses the database, so it runs in a worker thread, and closes the connection of that
    thread when it is done, as Django does after a request.

    Args:
        raw_token: Plaintext API token of the caller.
        name: Name of the tool.
        arguments: Arguments sent by the client.

    Returns:
        The result of the tool as JSON text.

    Raises:
        ToolError: When the token is not active, the principal may not do this, or the tool
            refuses the call; the message holds no data the token may not read.
    """
    try:
        token = authenticate_token(raw_token)
        if token is None:
            raise ToolError("The API token is missing, unknown or revoked.")
        with tenant_context(token.tenant_id):
            result = call_tool(Principal.from_token(token), name, arguments)
    except PermissionDenied as exc:
        raise ToolError("You are not allowed to do this.") from exc
    finally:
        close_old_connections()
    return json.dumps(result, cls=DjangoJSONEncoder, ensure_ascii=False)


async def _list_tools(
    ctx: ServerRequestContext[Any, Any], params: PaginatedRequestParams | None
) -> ListToolsResult:
    """List every assistant tool with the JSON schema of its arguments.

    Args:
        ctx: Context of the request, unused.
        params: Pagination parameters, unused: the list fits in one page.

    Returns:
        The tools.
    """
    return ListToolsResult(
        tools=[
            Tool(
                name=tool.name,
                description=tool.description,
                input_schema=tool.arguments.model_json_schema(),
            )
            for tool in TOOLS.values()
        ]
    )


def build_server(raw_token: str) -> Server[Any]:
    """Build the MCP server that runs the tools for one API token.

    Args:
        raw_token: Plaintext API token every call is made with.

    Returns:
        The server.
    """

    async def call(
        ctx: ServerRequestContext[Any, Any], params: CallToolRequestParams
    ) -> CallToolResult:
        """Run one tool call in a worker thread and wrap its outcome for the client.

        Args:
            ctx: Context of the request, unused.
            params: Name and arguments of the call.

        Returns:
            The JSON result of the tool, or an error result with the message of the refusal.
        """
        try:
            output = await anyio.to_thread.run_sync(
                run_tool, raw_token, params.name, params.arguments or {}
            )
        except ToolError as exc:
            return CallToolResult(content=[TextContent(type="text", text=str(exc))], is_error=True)
        return CallToolResult(content=[TextContent(type="text", text=output)])

    return Server("invoicehub", on_list_tools=_list_tools, on_call_tool=call)


def serve_stdio(raw_token: str) -> None:
    """Serve the tools over standard input and output until the client disconnects.

    Args:
        raw_token: Plaintext API token every call is made with.
    """

    async def main() -> None:
        """Run the server on the process streams."""
        server = build_server(raw_token)
        async with stdio_server() as (read, write):
            await server.run(read, write, server.create_initialization_options())

    anyio.run(main)
