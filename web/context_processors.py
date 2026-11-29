"""Template context shared by the pages of the tenant UI."""

from typing import Any

from django.http import HttpRequest

from tenancy.models import Tenant
from tenancy.permissions import Permission, has_permission, request_principal


def active_tenant(request: HttpRequest) -> dict[str, Any]:
    """Provide the active tenant to the pages of the web namespace.

    Other pages pay nothing. The tenant comes from the principal that the tenant middleware
    resolved from a verified membership, never from the raw session value.

    Args:
        request: Current request.

    Returns:
        A dictionary with the tenant and what the member may do in the settings, or an empty
        one outside the web pages or without a tenant.
    """
    match = request.resolver_match
    principal = request_principal(request)
    if match is None or match.namespace != "web" or principal is None:
        return {}
    return {
        "active_tenant": Tenant.objects.get(pk=principal.tenant_id),
        "can_view_settings": has_permission(principal, Permission.INVOICES_READ),
        "can_manage_tokens": has_permission(principal, Permission.TOKENS_MANAGE),
    }
