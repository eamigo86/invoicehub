"""The MCP server: the assistant tools for external agents, authenticated by API tokens.

Every call authenticates its token again, so a revoked token stops working on its next call. The
tenant of the token is active for the whole call and the tool runs through call_tool with the
principal of the token, so Row-Level Security, the permission service and the audit log apply
as they do in the app. Tenant and user never come from the tool arguments.

It serves stdio, with the token of the process, and Streamable HTTP, with a Bearer token on each
request. The HTTP app is ASGI, so it runs in its own process next to the WSGI web app.
"""

import json
from collections.abc import Mapping
from typing import Any

import anyio
import uvicorn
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
from starlette.applications import Starlette
from starlette.datastructures import Headers
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Receive, Scope, Send

from api.ratelimit import retry_after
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


def bearer_token(headers: Mapping[str, str]) -> str:
    """Read the credentials of a Bearer Authorization header.

    Args:
        headers: Headers of an HTTP request, read without regard to case.

    Returns:
        The text after the Bearer scheme, whatever its case, or empty when there is none.
    """
    scheme, _, credentials = headers.get("authorization", "").partition(" ")
    return credentials.strip() if scheme.lower() == "bearer" else ""


def build_server(raw_token: str = "") -> Server[Any]:
    """Build the MCP server that runs the tools.

    Args:
        raw_token: Plaintext API token of the stdio caller. Over HTTP each call uses the Bearer
            token of its own request instead.

    Returns:
        The server.
    """

    async def call(
        ctx: ServerRequestContext[Any, Any], params: CallToolRequestParams
    ) -> CallToolResult:
        """Run one tool call in a worker thread and wrap its outcome for the client.

        Args:
            ctx: Context of the request, which holds the HTTP request on that transport.
            params: Name and arguments of the call.

        Returns:
            The JSON result of the tool, or an error result with the message of the refusal.
        """
        token = raw_token if ctx.request is None else bearer_token(ctx.request.headers)
        try:
            output = await anyio.to_thread.run_sync(
                run_tool, token, params.name, params.arguments or {}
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


def refusal(raw_token: str) -> Response | None:
    """Refuse an HTTP request whose token is not active or is over its rate limit.

    The limit is the per-token one of the GraphQL endpoint, so a token has one budget across
    both APIs.

    Args:
        raw_token: Plaintext API token of the request, empty when it has none.

    Returns:
        None to let the request through, else a 401 or a 429 response that holds no data.
    """
    try:
        token = authenticate_token(raw_token)
    finally:
        close_old_connections()
    if token is None:
        challenge = 'Bearer error="invalid_token"' if raw_token else "Bearer"
        return JSONResponse(
            {"detail": "An active API token is required."},
            status_code=401,
            headers={"WWW-Authenticate": challenge},
        )
    wait = retry_after(token.pk)
    if wait is not None:
        return JSONResponse(
            {"detail": "Rate limit exceeded."}, status_code=429, headers={"Retry-After": str(wait)}
        )
    return None


class TokenGate:
    """ASGI middleware that admits HTTP requests only with an active token within its limit."""

    def __init__(self, app: ASGIApp) -> None:
        """Wrap an app.

        Args:
            app: App the admitted requests go to.
        """
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Answer a request that has no active token or is over its limit, else pass it on.

        Args:
            scope: Connection scope; only HTTP requests are checked, lifespan events pass.
            receive: Channel of incoming messages.
            send: Channel of outgoing messages.
        """
        if scope["type"] == "http":
            raw = bearer_token(Headers(scope=scope))
            response = await anyio.to_thread.run_sync(refusal, raw)
            if response is not None:
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)


def http_app(host: str = "127.0.0.1") -> Starlette:
    """Build the Streamable HTTP app that serves the tools at /mcp.

    It is stateless and answers in JSON, so any process can serve any request, and every request
    is authenticated by its own Bearer token.

    Args:
        host: Interface the server listens on; a loopback one turns on the SDK protection
            against DNS rebinding.

    Returns:
        The ASGI app.
    """
    app = build_server().streamable_http_app(stateless_http=True, json_response=True, host=host)
    app.add_middleware(TokenGate)
    return app


def serve_http(host: str, port: int) -> None:
    """Serve the Streamable HTTP app with uvicorn until the process is stopped.

    Args:
        host: Interface to listen on.
        port: Port to listen on.
    """
    uvicorn.run(http_app(host), host=host, port=port)
