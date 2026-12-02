"""Admin registration for assistant models: the model calls and their usage per use case."""

from datetime import date
from typing import Any

from django.contrib import admin
from django.http import HttpRequest, HttpResponse
from django.template.response import TemplateResponse
from django.utils import timezone
from unfold.decorators import action  # type: ignore[import-untyped]

from reconciliation.admin import format_percent
from tenancy.admin import TenantModelAdmin

from .models import LLMCall
from .services import usage_by_use_case


def format_micros(micros: int) -> str:
    """Show millionths of a dollar as dollars to the micro, using integer math.

    Args:
        micros: Amount in millionths of a dollar.

    Returns:
        For example 1.234567 USD.
    """
    whole, fraction = divmod(micros, 1_000_000)
    return f"{whole:,}.{fraction:06d} USD"


@admin.register(LLMCall)
class LLMCallAdmin(TenantModelAdmin):
    """Read-only list of the model calls, with a page of their usage per use case."""

    list_display = ["created_at", "use_case", "model", "outcome", "latency_ms", "cost"]
    list_filter = ["use_case", "outcome"]
    actions_list = ["usage"]

    @admin.display(description="Cost")
    def cost(self, obj: LLMCall) -> str:
        """Show the cost of a call in dollars.

        Args:
            obj: Call to describe.

        Returns:
            The cost, for example 0.000123 USD.
        """
        return format_micros(obj.cost_micros)

    @action(description="Usage per use case", url_path="usage", permissions=["view"])  # type: ignore[untyped-decorator]
    def usage(self, request: HttpRequest) -> HttpResponse:
        """Show the active tenant's cost, calls, latency and failure rates per use case.

        The month query parameter, as YYYY-MM, picks a UTC month; the current month is shown
        when it is missing or malformed.

        Args:
            request: Current request.

        Returns:
            The rendered page.
        """
        try:
            month: date | None = date.fromisoformat(f"{request.GET.get('month', '')}-01")
        except ValueError:
            month = None
        rows = [
            [
                usage.use_case.label,
                usage.calls,
                format_micros(usage.cost_micros),
                f"{usage.p50_ms} ms",
                f"{usage.p95_ms} ms",
                format_percent(usage.errors, usage.calls),
                format_percent(usage.invalid, usage.calls),
            ]
            for usage in usage_by_use_case(month)
        ]
        headers = ["Use case", "Calls", "Cost", "p50", "p95", "Error rate", "Invalid rate"]
        context = {
            **self.admin_site.each_context(request),
            "opts": self.opts,
            "title": "AI usage per use case",
            "month": (month or timezone.now().date()).strftime("%Y-%m"),
            "table": {"headers": headers, "rows": rows},
        }
        return TemplateResponse(request, "admin/assistant/llmcall/usage.html", context).render()

    def has_add_permission(self, request: HttpRequest) -> bool:
        """Refuse adding calls, which only the model client records.

        Args:
            request: Current request.

        Returns:
            False.
        """
        return False

    def has_change_permission(self, request: HttpRequest, obj: Any = None) -> bool:
        """Refuse changing calls, which are a record of spend.

        Args:
            request: Current request.
            obj: Call being changed, if any.

        Returns:
            False.
        """
        return False

    def has_delete_permission(self, request: HttpRequest, obj: Any = None) -> bool:
        """Refuse deleting calls, which the monthly budget counts.

        Args:
            request: Current request.
            obj: Call being deleted, if any.

        Returns:
            False.
        """
        return False
