"""Template context shared by the pages of the tenant UI."""

from typing import Any

from django.http import HttpRequest

from tenancy.models import Tenant
from tenancy.permissions import request_principal


def active_tenant(request: HttpRequest) -> dict[str, Any]:
    """Provide the active tenant to the pages of the web namespace.

    Other pages pay nothing. The tenant comes from the principal that the tenant middleware
    resolved from a verified membership, never from the raw session value.

    Args:
        request: Current request.

    Returns:
        A dictionary with the tenant, or an empty one outside the web pages or without a tenant.
    """
    match = request.resolver_match
    principal = request_principal(request)
    if match is None or match.namespace != "web" or principal is None:
        return {}
    return {"active_tenant": Tenant.objects.get(pk=principal.tenant_id)}
