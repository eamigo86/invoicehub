"""Management command that serves the assistant tools over MCP."""

import os
from typing import Any

from django.core.management.base import BaseCommand, CommandError

from assistant import mcp_server
from tenancy.tokens import authenticate_token


class Command(BaseCommand):
    """Serve the assistant tools over stdio for a local MCP client such as Claude Desktop."""

    help = (
        f"Serve the assistant tools over MCP on standard input and output, with the API token in "
        f"{mcp_server.TOKEN_ENV}."
    )

    def handle(self, *args: Any, **options: Any) -> None:
        """Check the token of the environment, then serve until the client disconnects.

        Nothing else is written to standard output, which carries the protocol.

        Args:
            *args: Positional arguments, unused.
            **options: Parsed options, unused.

        Raises:
            CommandError: When the token is missing, unknown or revoked.
        """
        raw = os.environ.get(mcp_server.TOKEN_ENV, "")
        if authenticate_token(raw) is None:
            raise CommandError(f"Set {mcp_server.TOKEN_ENV} to an active API token.")
        mcp_server.serve_stdio(raw)
