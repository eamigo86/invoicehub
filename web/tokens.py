"""Views of the API token settings: list, issue and revoke.

They only call the services, and every one of them needs tokens:manage. A token is issued
with a name and scopes only: the development flag and a chosen token value of issue_token are
never reachable from here.
"""

from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect, render
from django.utils.cache import add_never_cache_headers
from django.views.decorators.http import require_http_methods, require_POST

from tenancy.permissions import Permission, Principal, has_permission, request_principal
from tenancy.tokens import issue_token, list_api_tokens, revoke_token
from web.forms import TokenForm
from web.views import tenant_required


def _manager(request: HttpRequest) -> Principal:
    """Return the principal of a request that may manage API tokens.

    Args:
        request: Current request.

    Returns:
        The principal.

    Raises:
        PermissionDenied: When the member lacks tokens:manage.
    """
    principal = request_principal(request)
    if principal is None or not has_permission(principal, Permission.TOKENS_MANAGE):
        raise PermissionDenied
    return principal


@tenant_required
def tokens(request: HttpRequest) -> HttpResponse:
    """List the API tokens of the active tenant, revoked ones included.

    Args:
        request: Current request of a signed-in user with an active tenant.

    Returns:
        The page.
    """
    rows = list_api_tokens(_manager(request))
    return render(request, "web/settings_tokens.html", {"rows": rows})


@tenant_required
@require_http_methods(["GET", "POST"])
def token_new(request: HttpRequest) -> HttpResponse:
    """Show the new token form and issue the token.

    The response to a valid post is the only place the plaintext ever appears. It is rendered
    straight from the service result, never redirected to, stored or cached.

    Args:
        request: Current request.

    Returns:
        The form with status 200 or 422, or the page that shows the plaintext once.
    """
    principal = _manager(request)
    status = 200
    if request.method == "POST":
        form = TokenForm(request.POST)
        if form.is_valid():
            try:
                token, plaintext = issue_token(
                    principal,
                    form.cleaned_data["name"],
                    form.cleaned_data["scopes"],
                    created_by=request.user,  # type: ignore[arg-type]
                )
            except ValidationError as error:
                form.add_error(None, error)
            else:
                response = render(
                    request,
                    "web/settings_token_issued.html",
                    {"token": token, "plaintext": plaintext},
                )
                add_never_cache_headers(response)
                response["Cache-Control"] += ", no-store"
                return response
        status = 422
    else:
        form = TokenForm()
    return render(request, "web/settings_token_form.html", {"form": form}, status=status)


@tenant_required
@require_POST
def token_revoke(request: HttpRequest, pk: int) -> HttpResponse:
    """Revoke a token of the active tenant.

    Args:
        request: Current request.
        pk: Primary key of the token.

    Returns:
        A redirect to the list.
    """
    token = revoke_token(_manager(request), pk)
    messages.success(request, f"{token.name} was revoked.")
    return redirect("web:tokens")
