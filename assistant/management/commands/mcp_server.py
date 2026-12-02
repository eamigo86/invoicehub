"""Management command that serves the assistant tools over MCP."""

import os
from typing import Any

from django.core.management.base import BaseCommand, CommandError, CommandParser

from assistant import mcp_server
from tenancy.tokens import authenticate_token


class Command(BaseCommand):
    """Serve the assistant tools over stdio for a local client, or over Streamable HTTP."""

    help = (
        f"Serve the assistant tools over MCP: on standard input and output, with the API token in "
        f"{mcp_server.TOKEN_ENV}, or over Streamable HTTP at /mcp, with a Bearer token on each "
        f"request."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        """Declare the command options.

        Args:
            parser: Parser to add the options to.
        """
        parser.add_argument("--transport", choices=["stdio", "http"], default="stdio")
        parser.add_argument("--host", default="127.0.0.1", help="HTTP interface to listen on.")
        parser.add_argument("--port", type=int, default=8001, help="HTTP port to listen on.")

    def handle(self, *args: Any, **options: Any) -> None:
        """Serve until the client disconnects or the process is stopped.

        Over stdio the token of the environment is checked first, and nothing else is written to
        standard output, which carries the protocol.

        Args:
            *args: Positional arguments, unused.
            **options: Parsed options.

        Raises:
            CommandError: When stdio is chosen and the token is missing, unknown or revoked.
        """
        if options["transport"] == "http":
            mcp_server.serve_http(options["host"], options["port"])
            return
        raw = os.environ.get(mcp_server.TOKEN_ENV, "")
        if authenticate_token(raw) is None:
            raise CommandError(f"Set {mcp_server.TOKEN_ENV} to an active API token.")
        mcp_server.serve_stdio(raw)
