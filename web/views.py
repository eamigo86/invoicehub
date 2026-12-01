"""Views of the tenant UI. They only call the services."""

import uuid
from collections.abc import Callable
from dataclasses import dataclass
from functools import wraps
from typing import Any
from urllib.parse import urlencode

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db.models import ProtectedError, QuerySet
from django.http import FileResponse, HttpRequest, HttpResponse
from django.http.response import HttpResponseBase
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_http_methods, require_POST

from billing.models import Invoice
from billing.pdf import tax_breakdown
from billing.services import (
    CREDITABLE_STATUSES,
    delete_customer,
    delete_product,
    invoice_summary,
    list_customers,
    list_invoice_emails,
    list_invoices,
    list_overdue_invoices,
    list_products,
    list_reminders,
    save_customer,
    save_product,
)
from reconciliation.services import reconciliation_summary
from tenancy.permissions import Permission, Principal, has_permission, request_principal
from web.forms import CatalogForm, CustomerForm, InvoiceFilterForm, PaymentForm, ProductForm

View = Callable[..., HttpResponseBase]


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
    def wrapper(request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponseBase:
        if request_principal(request) is None:
            query = urlencode({"next": request.get_full_path()}, safe="/")
            return redirect(f"{reverse('tenancy:list')}?{query}")
        return view(request, *args, **kwargs)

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
        "ai_enabled": bool(settings.OPENROUTER_API_KEY),
    }
    return render(request, "web/dashboard.html", context)


@dataclass
class Catalog:
    """What the generic list, form and delete views need to know about one kind of row.

    Attributes:
        name: Singular label, also the prefix of the URL names.
        title: Heading of the list page.
        rows: Read service that lists the rows the principal may see.
        form: Form class that parses the input.
        save: Service that persists a row.
        remove: Service that deletes a row.
        table: Template of the table fragment.
        in_use: Text that follows the name when a row cannot be deleted because it is used.
    """

    name: str
    title: str
    rows: Callable[[Principal | None], QuerySet[Any]]
    form: type[CatalogForm]
    save: Callable[..., Any]
    remove: Callable[[Principal | None, Any], None]
    table: str
    in_use: str

    def url(self, kind: str) -> str:
        """Build the namespaced URL name of one of the pages.

        Args:
            kind: Page kind, such as list, new, edit or delete.

        Returns:
            The URL name.
        """
        return f"web:{self.name}_{kind}"

    @property
    def list_url(self) -> str:
        """URL name of the list page."""
        return f"web:{self.name}s"

    @property
    def new_url(self) -> str:
        """URL name of the create page."""
        return self.url("new")

    @property
    def edit_url(self) -> str:
        """URL name of the edit page."""
        return self.url("edit")

    @property
    def delete_url(self) -> str:
        """URL name of the delete endpoint."""
        return self.url("delete")


CUSTOMERS = Catalog(
    name="customer",
    title="Customers",
    rows=list_customers,
    form=CustomerForm,
    save=save_customer,
    remove=delete_customer,
    table="web/_customer_table.html",
    in_use="has invoices and cannot be deleted.",
)

PRODUCTS = Catalog(
    name="product",
    title="Products",
    rows=list_products,
    form=ProductForm,
    save=save_product,
    remove=delete_product,
    table="web/_product_table.html",
    in_use="is used on invoice lines and cannot be deleted.",
)


def _is_htmx(request: HttpRequest) -> bool:
    """Tell whether HTMX sent the request.

    Args:
        request: Current request.

    Returns:
        True for an HTMX request, which wants a fragment.
    """
    return request.headers.get("HX-Request") == "true"


def _writer(request: HttpRequest) -> Principal:
    """Return the principal of a request that may change catalog rows.

    Args:
        request: Current request.

    Returns:
        The principal.

    Raises:
        PermissionDenied: When the member may not write invoicing data.
    """
    principal = request_principal(request)
    if principal is None or not has_permission(principal, Permission.INVOICES_WRITE):
        raise PermissionDenied
    return principal


def _list(
    request: HttpRequest, catalog: Catalog, *, status: int = 200, error: str = ""
) -> HttpResponse:
    """Render the rows, as a fragment for HTMX or as a page otherwise.

    Args:
        request: Current request.
        catalog: Kind of row to list.
        status: HTTP status of the response.
        error: Message shown above the rows, if any.

    Returns:
        The response.
    """
    context = {"catalog": catalog, "error": error, **_table_context(request, catalog)}
    template = catalog.table if _is_htmx(request) else "web/catalog_list.html"
    return render(request, template, context, status=status)


def _form(request: HttpRequest, catalog: Catalog, pk: int | None = None) -> HttpResponse:
    """Show, validate and save the create or edit form of a row.

    Args:
        request: Current request.
        catalog: Kind of row to edit.
        pk: Primary key of the row to edit, or None to create one.

    Returns:
        The form with status 200 or 422, the refreshed table for HTMX after a save, or a
        redirect to the list after a save without HTMX.
    """
    principal = _writer(request)
    row = None if pk is None else get_object_or_404(catalog.rows(principal), pk=pk)
    status = 200
    if request.method == "POST":
        form = catalog.form(request.POST, instance=row)
        if form.is_valid():
            try:
                saved = catalog.save(principal, form.save(commit=False))
            except ValidationError as error:
                form.apply_service_errors(error)
            else:
                if _is_htmx(request):
                    context = {"catalog": catalog, **_table_context(request, catalog)}
                    return render(request, "web/_catalog_saved.html", context)
                messages.success(request, f"{saved} was saved.")
                return redirect(catalog.list_url)
        status = 422
    else:
        form = catalog.form(instance=row)
    action = reverse(catalog.new_url) if row is None else reverse(catalog.edit_url, args=[row.pk])
    context = {
        "catalog": catalog,
        "form": form,
        "action": action,
        "heading": f"New {catalog.name}" if row is None else f"Edit {row}",
    }
    template = "web/_catalog_form.html" if _is_htmx(request) else "web/catalog_form.html"
    return render(request, template, context, status=status)


def _table_context(request: HttpRequest, catalog: Catalog) -> dict[str, Any]:
    """Build the context of the table fragment that follows a save.

    Args:
        request: Current request.
        catalog: Kind of row to list.

    Returns:
        The rows and whether the member may change them.
    """
    principal = request_principal(request)
    return {
        "rows": catalog.rows(principal).order_by("name"),
        "can_write": has_permission(principal, Permission.INVOICES_WRITE),
    }


def _delete(request: HttpRequest, catalog: Catalog, pk: int) -> HttpResponse:
    """Delete a row, or explain why it is kept.

    Args:
        request: Current request.
        catalog: Kind of row to delete.
        pk: Primary key of the row.

    Returns:
        The refreshed list, or the list with status 409 when other rows still use the row.
    """
    principal = _writer(request)
    row = get_object_or_404(catalog.rows(principal), pk=pk)
    label = str(row)
    try:
        catalog.remove(principal, row)
    except ProtectedError:
        return _list(request, catalog, status=409, error=f"{label} {catalog.in_use}")
    if _is_htmx(request):
        return _list(request, catalog)
    messages.success(request, f"{label} was deleted.")
    return redirect(catalog.list_url)


@tenant_required
def customers(request: HttpRequest) -> HttpResponse:
    """List the customers of the active tenant.

    Args:
        request: Current request of a signed-in user with an active tenant.

    Returns:
        The page, or the table fragment for HTMX.
    """
    return _list(request, CUSTOMERS)


@tenant_required
@require_http_methods(["GET", "POST"])
def customer_new(request: HttpRequest) -> HttpResponse:
    """Show the new customer form and create the customer.

    Args:
        request: Current request.

    Returns:
        The form, the refreshed table, or a redirect.
    """
    return _form(request, CUSTOMERS)


@tenant_required
@require_http_methods(["GET", "POST"])
def customer_edit(request: HttpRequest, pk: int) -> HttpResponse:
    """Show the edit form of a customer and save it.

    Args:
        request: Current request.
        pk: Primary key of the customer.

    Returns:
        The form, the refreshed table, or a redirect.
    """
    return _form(request, CUSTOMERS, pk)


@tenant_required
@require_POST
def customer_delete(request: HttpRequest, pk: int) -> HttpResponse:
    """Delete a customer.

    Args:
        request: Current request.
        pk: Primary key of the customer.

    Returns:
        The refreshed table, or a redirect.
    """
    return _delete(request, CUSTOMERS, pk)


@tenant_required
def products(request: HttpRequest) -> HttpResponse:
    """List the products of the active tenant.

    Args:
        request: Current request of a signed-in user with an active tenant.

    Returns:
        The page, or the table fragment for HTMX.
    """
    return _list(request, PRODUCTS)


@tenant_required
@require_http_methods(["GET", "POST"])
def product_new(request: HttpRequest) -> HttpResponse:
    """Show the new product form and create the product.

    Args:
        request: Current request.

    Returns:
        The form, the refreshed table, or a redirect.
    """
    return _form(request, PRODUCTS)


@tenant_required
@require_http_methods(["GET", "POST"])
def product_edit(request: HttpRequest, pk: int) -> HttpResponse:
    """Show the edit form of a product and save it.

    Args:
        request: Current request.
        pk: Primary key of the product.

    Returns:
        The form, the refreshed table, or a redirect.
    """
    return _form(request, PRODUCTS, pk)


@tenant_required
@require_POST
def product_delete(request: HttpRequest, pk: int) -> HttpResponse:
    """Delete a product.

    Args:
        request: Current request.
        pk: Primary key of the product.

    Returns:
        The refreshed table, or a redirect.
    """
    return _delete(request, PRODUCTS, pk)


INVOICES_PER_PAGE = 50
"""Rows of one page of the invoice list."""


@tenant_required
def invoices(request: HttpRequest) -> HttpResponse:
    """List the invoices of the active tenant, filtered by the query string and paginated.

    A filter value that does not validate lists nothing and answers 422, so a tampered customer
    id never widens the list.

    Args:
        request: Current request of a signed-in user with an active tenant.

    Returns:
        The page, or the table fragment for HTMX.
    """
    principal = request_principal(request)
    form = InvoiceFilterForm(request.GET, list_customers(principal).order_by("name"))
    rows = list_invoices(principal).select_related("customer").order_by("-created_at", "-pk")
    status = 200
    if form.is_valid():
        rows = form.narrow(rows)
    else:
        rows, status = rows.none(), 422
    page = Paginator(rows, INVOICES_PER_PAGE).get_page(request.GET.get("page"))
    # ponytail: balance_due() costs two queries per row, at most 100 a page; annotate if slow.
    shown = [(row, row.balance_due() if _has_balance(row) else None) for row in page]
    filters = request.GET.copy()
    filters.pop("page", None)
    context = {
        "form": form,
        "page": page,
        "rows": shown,
        "query": f"{filters.urlencode()}&" if filters else "",
        "can_write": has_permission(principal, Permission.INVOICES_WRITE),
        "ai_enabled": bool(settings.OPENROUTER_API_KEY),
    }
    template = "web/_invoice_table.html" if _is_htmx(request) else "web/invoice_list.html"
    return render(request, template, context, status=status)


def _has_balance(invoice: Invoice) -> bool:
    """Tell whether the balance due of an invoice means something.

    Args:
        invoice: Invoice of a row.

    Returns:
        True for an invoice that was issued and not voided; drafts, credit notes and voided
        invoices have no balance to collect.
    """
    return invoice.kind == Invoice.Kind.INVOICE and invoice.status not in (
        Invoice.Status.DRAFT,
        Invoice.Status.VOIDED,
    )


def _invoice(request: HttpRequest, pk: uuid.UUID) -> Invoice:
    """Look an invoice up among the ones the member may read.

    Args:
        request: Current request.
        pk: Primary key of the invoice.

    Returns:
        The invoice, with its customer and original loaded; an id that matches no invoice of
        the active tenant is a 404.
    """
    rows = list_invoices(request_principal(request)).select_related("customer", "original")
    return get_object_or_404(rows, pk=pk)


@tenant_required
def invoice_detail(request: HttpRequest, pk: uuid.UUID) -> HttpResponse:
    """Show an invoice: header, customer, lines, taxes, totals and its payments.

    Args:
        request: Current request of a signed-in user with an active tenant.
        pk: Primary key of the invoice.

    Returns:
        The page, or for an HTMX poll only the PDF block, the status and the emails, so a poll
        never renders the layout and never consumes a flash message.
    """
    invoice = _invoice(request, pk)
    if _is_htmx(request):
        return detail_response(request, invoice, template="web/invoice_detail.html#live")
    return detail_response(request, invoice)


def detail_response(
    request: HttpRequest,
    invoice: Invoice,
    status: int = 200,
    payment_form: PaymentForm | None = None,
    template: str = "web/invoice_detail.html",
) -> HttpResponse:
    """Render the detail page of an invoice, with the actions its state and the member allow.

    Args:
        request: Current request of a signed-in user with an active tenant.
        invoice: Invoice to show, with its customer and original loaded.
        status: HTTP status of the response.
        payment_form: Payment form to show, such as one bound to refused input; a fresh one by
            default.
        template: Template to render, the whole page by default.

    Returns:
        The page.
    """
    # The customer of an issued invoice is the frozen copy, so a later edit never changes it.
    customer = invoice.customer_details or {
        "name": invoice.customer.name,
        "tax_id": invoice.customer.tax_id,
        "address_line1": invoice.customer.address_line1,
        "city": invoice.customer.city,
        "country": invoice.customer.country,
    }
    principal = request_principal(request)
    can_write = has_permission(principal, Permission.INVOICES_WRITE)
    is_draft = invoice.status == Invoice.Status.DRAFT
    sends = list(list_invoice_emails(principal).filter(invoice=invoice).order_by("-created_at"))
    context = {
        "invoice": invoice,
        "customer": customer,
        "lines": invoice.lines.all(),
        "breakdown": tax_breakdown(invoice),
        "allocations": invoice.allocations.select_related("payment").order_by(
            "payment__value_date"
        ),
        "credited": invoice.credited_total(),
        "balance": invoice.balance_due() if _has_balance(invoice) else None,
        "pdf_ready": bool(invoice.pdf),
        "can_write": can_write,
        "can_edit": invoice.kind == Invoice.Kind.INVOICE and is_draft and can_write,
        "can_issue": is_draft and can_write,
        "can_credit": invoice.kind == Invoice.Kind.INVOICE
        and invoice.status in CREDITABLE_STATUSES
        and can_write,
        "can_send": can_write
        and invoice.status not in (Invoice.Status.DRAFT, Invoice.Status.VOIDED),
        # A new key with every render: a double submit repeats it and is sent once.
        "send_key": uuid.uuid4(),
        "send_recipients": ", ".join((invoice.customer_details or {}).get("emails", [])),
        "payment_form": payment_form,
        "sends": sends,
        "can_remind": can_write and list_overdue_invoices(principal).filter(pk=invoice.pk).exists(),
        "reminders": list(
            list_reminders(principal).filter(invoice=invoice).select_related("email")
        ),
        "sends_pending": any(send.sent_at is None for send in sends),
    }
    payable = invoice.kind == Invoice.Kind.INVOICE and invoice.status in Invoice.PAYABLE_STATUSES
    owed = invoice.balance_due() if payable else 0
    if payment_form is None and can_write and owed > 0:
        context["payment_form"] = PaymentForm(None, owed, invoice.currency, timezone.localdate())
    return render(request, template, context, status=status)


@tenant_required
def invoice_pdf(request: HttpRequest, pk: uuid.UUID) -> HttpResponseBase:
    """Download the stored PDF of an issued invoice; it is never rendered here.

    Args:
        request: Current request of a signed-in user with an active tenant.
        pk: Primary key of the invoice.

    Returns:
        The file as an attachment named after the invoice number, or a 404 that says why there
        is no file: a draft, or an invoice the render task has not reached yet.
    """
    invoice = _invoice(request, pk)
    if invoice.status == Invoice.Status.DRAFT:
        return HttpResponse("A draft has no PDF.", status=404, content_type="text/plain")
    try:
        file = invoice.pdf.open("rb") if invoice.pdf else None
    except FileNotFoundError:
        file = None
    if file is None:
        message = "The PDF has not been rendered yet. Try again in a moment."
        return HttpResponse(message, status=404, content_type="text/plain")
    return FileResponse(
        file,
        as_attachment=True,
        filename=f"{invoice.reference}.pdf",
        content_type="application/pdf",
    )
