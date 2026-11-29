"""Views of the tenant UI. They only call the services."""

from collections.abc import Callable
from functools import wraps
from urllib.parse import urlencode

from django.contrib.auth.decorators import login_required
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse

from billing.services import invoice_summary
from reconciliation.services import reconciliation_summary
from tenancy.permissions import request_principal

View = Callable[[HttpRequest], HttpResponse]


def tenant_required(view: View) -> View:
    """Require a signed-in user whose session has an active tenant.

    Anonymous visitors go to the login; users with no active tenant go to the tenant picker,
    which sends them back to the page once they have chosen.

    Args:
        view: View to protect.

    Returns:
        The protected view.
    """

    @wraps(view)
    def wrapper(request: HttpRequest) -> HttpResponse:
        if request_principal(request) is None:
            query = urlencode({"next": request.get_full_path()}, safe="/")
            return redirect(f"{reverse('tenancy:list')}?{query}")
        return view(request)

    return login_required(wrapper)


@tenant_required
def dashboard(request: HttpRequest) -> HttpResponse:
    """Show the open and overdue invoices and the state of the reconciliation queue.

    Args:
        request: Current request of a signed-in user with an active tenant.

    Returns:
        The dashboard page.
    """
    principal = request_principal(request)
    context = {
        "invoices": invoice_summary(principal),
        "reconciliation": reconciliation_summary(principal),
    }
    return render(request, "web/dashboard.html", context)
