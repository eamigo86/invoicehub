"""Views of the company settings: issuer details, tax rates and invoice series.

They only call the services. Everyone who can read invoices can read these pages; every write
needs settings:manage, so a viewer or an accountant gets a 403 and is offered no controls.
"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import ProtectedError, QuerySet
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_http_methods, require_POST

from billing.services import (
    delete_series,
    delete_tax_rate,
    get_issuer,
    list_series,
    list_tax_rates,
    save_series,
    save_tax_rate,
    update_issuer,
)
from tenancy.permissions import Permission, Principal, has_permission, request_principal
from web.forms import CatalogForm, IssuerForm, SeriesForm, TaxRateForm
from web.views import tenant_required


def _manager(request: HttpRequest) -> Principal:
    """Return the principal of a request that may change the company settings.

    Args:
        request: Current request.

    Returns:
        The principal.

    Raises:
        PermissionDenied: When the member lacks settings:manage.
    """
    principal = request_principal(request)
    if principal is None or not has_permission(principal, Permission.SETTINGS_MANAGE):
        raise PermissionDenied
    return principal


@dataclass
class Section:
    """What the list, form and delete views need to know about one kind of setting row.

    Attributes:
        name: Singular name, also the prefix of the URL names.
        list_url: URL name of the list page.
        rows: Read service that lists the rows the principal may see.
        form: Form class that parses the input.
        save: Service that persists a row.
        remove: Service that deletes a row.
        template: Template of the list page.
        in_use: Text that follows the row label when it cannot be deleted.
    """

    name: str
    list_url: str
    rows: Callable[[Principal | None], QuerySet[Any]]
    form: type[CatalogForm]
    save: Callable[..., Any]
    remove: Callable[[Principal | None, Any], None]
    template: str
    in_use: str

    def url(self, kind: str) -> str:
        """Build the namespaced URL name of one of the pages.

        Args:
            kind: Page kind, such as new, edit or delete.

        Returns:
            The URL name.
        """
        return f"web:{self.name}_{kind}"


TAX_RATES = Section(
    name="tax_rate",
    list_url="web:tax_rates",
    rows=list_tax_rates,
    form=TaxRateForm,
    save=save_tax_rate,
    remove=delete_tax_rate,
    template="web/settings_tax_rates.html",
    in_use="is used on invoices and cannot be deleted.",
)

SERIES = Section(
    name="series",
    list_url="web:series_list",
    rows=list_series,
    form=SeriesForm,
    save=save_series,
    remove=delete_series,
    template="web/settings_series.html",
    in_use="has issued numbers and cannot be deleted.",
)


def _list(
    request: HttpRequest, section: Section, *, status: int = 200, error: str = ""
) -> HttpResponse:
    """Render the rows of a section.

    Args:
        request: Current request.
        section: Kind of row to list.
        status: HTTP status of the response.
        error: Message shown above the rows, if any.

    Returns:
        The page.
    """
    principal = request_principal(request)
    context = {
        "section": section,
        "rows": section.rows(principal).order_by("pk"),
        "can_write": has_permission(principal, Permission.SETTINGS_MANAGE),
        "error": error,
    }
    return render(request, section.template, context, status=status)


def _form(request: HttpRequest, section: Section, pk: int | None = None) -> HttpResponse:
    """Show, validate and save the create or edit form of a row.

    Args:
        request: Current request.
        section: Kind of row to edit.
        pk: Primary key of the row to edit, or None to create one.

    Returns:
        The form with status 200 or 422, or a redirect to the list after a save.
    """
    principal = _manager(request)
    row = None if pk is None else get_object_or_404(section.rows(principal), pk=pk)
    status = 200
    if request.method == "POST":
        form = section.form(request.POST, instance=row)
        if form.is_valid():
            try:
                saved = section.save(principal, form.save(commit=False))
            except ValidationError as error:
                form.apply_service_errors(error)
            else:
                messages.success(request, f"{saved} was saved.")
                return redirect(section.list_url)
        status = 422
    else:
        form = section.form(instance=row)
    context = {
        "form": form,
        "action": reverse(section.url("new" if row is None else "edit"), args=[pk] if pk else []),
        "heading": f"New {section.name.replace('_', ' ')}" if row is None else f"Edit {row}",
        "back": reverse(section.list_url),
        "can_write": True,
    }
    return render(request, "web/settings_form.html", context, status=status)


def _delete(request: HttpRequest, section: Section, pk: int) -> HttpResponse:
    """Delete a row, or explain why it is kept.

    Args:
        request: Current request.
        section: Kind of row to delete.
        pk: Primary key of the row.

    Returns:
        A redirect to the list, or the list with status 409 when invoices still use the row.
    """
    principal = _manager(request)
    row = get_object_or_404(section.rows(principal), pk=pk)
    label = str(row)
    try:
        section.remove(principal, row)
    except ProtectedError:
        return _list(request, section, status=409, error=f"{label} {section.in_use}")
    messages.success(request, f"{label} was deleted.")
    return redirect(section.list_url)


@tenant_required
@require_http_methods(["GET", "POST"])
def settings(request: HttpRequest) -> HttpResponse:
    """Show the issuer details of the active tenant and save them.

    Only the issuer fields are read from the form, and the tenant is always the active one.

    Args:
        request: Current request.

    Returns:
        The form with status 200 or 422, or a redirect back to it after a save.
    """
    principal = _manager(request) if request.method == "POST" else request_principal(request)
    tenant = get_issuer(principal)
    status = 200
    if request.method == "POST":
        form = IssuerForm(request.POST, instance=tenant)
        if form.is_valid():
            try:
                update_issuer(principal, form.save(commit=False))
            except ValidationError as error:
                form.apply_service_errors(error)
            else:
                messages.success(request, "Company details were saved.")
                return redirect("web:settings")
        status = 422
    else:
        form = IssuerForm(instance=tenant)
    can_write = has_permission(principal, Permission.SETTINGS_MANAGE)
    if not can_write:
        for field in form.fields.values():
            field.disabled = True
    context = {
        "form": form,
        "action": reverse("web:settings"),
        "heading": "Company details",
        "can_write": can_write,
    }
    return render(request, "web/settings_form.html", context, status=status)


@tenant_required
def tax_rates(request: HttpRequest) -> HttpResponse:
    """List the tax rates of the active tenant.

    Args:
        request: Current request of a signed-in user with an active tenant.

    Returns:
        The page.
    """
    return _list(request, TAX_RATES)


@tenant_required
@require_http_methods(["GET", "POST"])
def tax_rate_new(request: HttpRequest) -> HttpResponse:
    """Show the new tax rate form and create the rate.

    Args:
        request: Current request.

    Returns:
        The form, or a redirect to the list.
    """
    return _form(request, TAX_RATES)


@tenant_required
@require_http_methods(["GET", "POST"])
def tax_rate_edit(request: HttpRequest, pk: int) -> HttpResponse:
    """Show the edit form of a tax rate and save it.

    Args:
        request: Current request.
        pk: Primary key of the tax rate.

    Returns:
        The form, or a redirect to the list.
    """
    return _form(request, TAX_RATES, pk)


@tenant_required
@require_POST
def tax_rate_delete(request: HttpRequest, pk: int) -> HttpResponse:
    """Delete a tax rate that no invoice uses.

    Args:
        request: Current request.
        pk: Primary key of the tax rate.

    Returns:
        A redirect to the list, or the list with status 409 when the rate is used.
    """
    return _delete(request, TAX_RATES, pk)


@tenant_required
def series_list(request: HttpRequest) -> HttpResponse:
    """List the invoice series of the active tenant.

    Args:
        request: Current request of a signed-in user with an active tenant.

    Returns:
        The page.
    """
    return _list(request, SERIES)


@tenant_required
@require_http_methods(["GET", "POST"])
def series_new(request: HttpRequest) -> HttpResponse:
    """Show the new series form and create the series.

    Args:
        request: Current request.

    Returns:
        The form, or a redirect to the list.
    """
    return _form(request, SERIES)


@tenant_required
@require_http_methods(["GET", "POST"])
def series_edit(request: HttpRequest, pk: int) -> HttpResponse:
    """Show the edit form of a series and save its prefix.

    Args:
        request: Current request.
        pk: Primary key of the series.

    Returns:
        The form, or a redirect to the list.
    """
    return _form(request, SERIES, pk)


@tenant_required
@require_POST
def series_delete(request: HttpRequest, pk: int) -> HttpResponse:
    """Delete a series that numbered no invoice.

    Args:
        request: Current request.
        pk: Primary key of the series.

    Returns:
        A redirect to the list, or the list with status 409 when the series has issued numbers.
    """
    return _delete(request, SERIES, pk)
