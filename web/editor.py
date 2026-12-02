"""Views of the draft invoice editor. They only call the services."""

import uuid
from typing import Any

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.http import HttpRequest, HttpResponse, QueryDict
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_http_methods, require_POST

from billing.models import Invoice
from billing.pdf import format_basis_points
from billing.services import (
    InvalidTransition,
    delete_draft,
    draft_totals,
    list_customers,
    list_invoices,
    list_products,
    list_tax_rates,
    save_draft,
)
from tenancy.permissions import Principal
from web.forms import (
    DraftForm,
    LineForm,
    apply_suggestion,
    bound_lines,
    row_indexes,
    silence,
    stored_lines,
)
from web.views import _is_htmx, _writer, tenant_required


def _go(request: HttpRequest, url: str) -> HttpResponse:
    """Send the browser to a page, in the way that suits the kind of request.

    Args:
        request: Current request.
        url: Page to go to.

    Returns:
        A header that tells HTMX to navigate, or a redirect for a plain request.
    """
    if _is_htmx(request):
        response = HttpResponse()
        response["HX-Redirect"] = url
        return response
    return redirect(url)


def _refuse(request: HttpRequest, invoice: Invoice) -> HttpResponse:
    """Explain that only a draft can change and go to the page of the invoice.

    Args:
        request: Current request.
        invoice: Invoice that cannot be changed.

    Returns:
        The redirect to the detail page.
    """
    messages.error(request, "Only a draft invoice can be changed.")
    return _go(request, reverse("web:invoice_detail", args=[invoice.pk]))


def _is_draft(invoice: Invoice) -> bool:
    """Tell whether the editor may change an invoice.

    Args:
        invoice: Invoice of a request.

    Returns:
        True for a draft invoice; credit notes, issued and voided invoices are not edited here.
    """
    return invoice.kind == Invoice.Kind.INVOICE and invoice.status == Invoice.Status.DRAFT


def _next_index(lines: list[LineForm]) -> int:
    """Pick the number of a row added after the given ones.

    Args:
        lines: Rows already on the page.

    Returns:
        A number no row uses.
    """
    return max((line.index for line in lines), default=-1) + 1


def _totals(principal: Principal, lines: list[LineForm], currency: str) -> dict[str, Any]:
    """Calculate the totals block of the rows that are filled in.

    Args:
        principal: Acting principal, who may write invoices.
        lines: Row forms, bound to posted or stored values.
        currency: Currency code chosen on the form, or blank for the company default.

    Returns:
        The context of the totals fragment: the currency and, when every filled row is valid,
        the calculated amounts with the tax of each rate.
    """
    filled = [line for line in lines if line.has_changed()]
    result: dict[str, Any] = {"currency": currency, "totals": None}
    if not all([line.is_valid() for line in filled]):
        return result
    try:
        totals = draft_totals(principal, [line.draft_line() for line in filled])
    except ValidationError:
        return result
    result["totals"] = totals
    result["taxes"] = [
        (f"{rate.name} ({format_basis_points(rate.rate_bp)})", cents)
        for rate, cents in totals.breakdown.items()
    ]
    return result


def _render(
    request: HttpRequest,
    principal: Principal,
    invoice: Invoice,
    header: DraftForm,
    lines: list[LineForm],
    status: int = 200,
) -> HttpResponse:
    """Render the editor, as a fragment for HTMX or as a page otherwise.

    Args:
        request: Current request.
        principal: Acting principal, who may write invoices.
        invoice: Invoice being edited; an unsaved one for a new draft.
        header: Header form.
        lines: Row forms.
        status: HTTP status of the response.

    Returns:
        The response.
    """
    new = invoice._state.adding
    context = {
        **_totals(principal, lines, str(header["currency"].value() or "")),
        "invoice": invoice,
        "header": header,
        "lines": lines,
        "action": reverse(
            "web:invoice_new" if new else "web:invoice_edit", args=[] if new else [invoice.pk]
        ),
        "heading": "New draft" if new else "Edit draft",
        "cancel": reverse(
            "web:invoices" if new else "web:invoice_detail", args=[] if new else [invoice.pk]
        ),
    }
    template = "web/_invoice_editor.html" if _is_htmx(request) else "web/invoice_editor.html"
    return render(request, template, context, status=status)


def _save(
    request: HttpRequest,
    principal: Principal,
    invoice: Invoice,
    header: DraftForm,
    lines: list[LineForm],
) -> HttpResponse | None:
    """Validate the posted editor and save it as a draft.

    Rows nobody filled in are dropped. Service errors are added to the header form.

    Args:
        request: Current request.
        principal: Acting principal.
        invoice: Invoice being edited; an unsaved one for a new draft.
        header: Bound header form.
        lines: Bound row forms.

    Returns:
        The response that leaves the editor, or None when the form must be shown again.
    """
    filled = [line for line in lines if line.has_changed()]
    checks = [header.is_valid(), *[line.is_valid() for line in filled]]
    if not all(checks):
        return None
    data = header.cleaned_data
    invoice.customer = data["customer"]
    invoice.currency = data["currency"]
    invoice.due_date = data["due_date"]
    invoice.notes = data["notes"]
    try:
        saved = save_draft(principal, invoice, [line.draft_line() for line in filled])
    except InvalidTransition:
        return _refuse(request, invoice)
    except ValidationError as error:
        for message in error.messages:
            header.add_error(None, message)
        return None
    messages.success(request, "The draft was saved.")
    return _go(request, reverse("web:invoice_detail", args=[saved.pk]))


def _editor(request: HttpRequest, principal: Principal, invoice: Invoice) -> HttpResponse:
    """Show the editor of a draft, and save it, add a row or remove a row on POST.

    Args:
        request: Current request.
        principal: Acting principal, who may write invoices.
        invoice: Draft to edit; an unsaved invoice for a new draft.

    Returns:
        The editor, a redirect after a save, or a refusal for an invoice that is not a draft.
    """
    customers = list_customers(principal).order_by("name")
    products = list_products(principal).order_by("name")
    rates = list_tax_rates(principal).order_by("name")
    if request.method != "POST":
        initial = None
        if not invoice._state.adding:
            initial = {
                "customer": invoice.customer_id,
                "currency": invoice.currency,
                "due_date": invoice.due_date,
                "notes": invoice.notes,
            }
        lines = stored_lines(invoice.lines.all(), products, rates)
        blank = LineForm(None, 0, products, rates)
        return _render(
            request, principal, invoice, DraftForm(None, customers, initial), lines or [blank]
        )
    posted: QueryDict = request.POST
    if "apply_suggestion" in posted:
        posted = apply_suggestion(posted, request.POST["apply_suggestion"], products, rates)
    header = DraftForm(posted, customers)
    lines = bound_lines(posted, products, rates)
    if "apply_suggestion" in posted:
        silence(header, *lines)
        return _render(request, principal, invoice, header, lines)
    if "add_line" in request.POST or "remove_line" in request.POST:
        silence(header, *lines)
        drop = request.POST.get("remove_line", "")
        lines = [line for line in lines if str(line.index) != drop]
        if "add_line" in request.POST:
            lines.append(LineForm(None, _next_index(lines), products, rates))
        return _render(request, principal, invoice, header, lines)
    response = _save(request, principal, invoice, header, lines)
    return response or _render(request, principal, invoice, header, lines, status=422)


@tenant_required
@require_http_methods(["GET", "POST"])
def invoice_new(request: HttpRequest) -> HttpResponse:
    """Show the form of a new draft and create it.

    Args:
        request: Current request.

    Returns:
        The form, a redirect to the new draft, or the form again with status 422.
    """
    return _editor(request, _writer(request), Invoice())


@tenant_required
@require_http_methods(["GET", "POST"])
def invoice_edit(request: HttpRequest, pk: uuid.UUID) -> HttpResponse:
    """Show the editor of a draft and save it.

    Args:
        request: Current request.
        pk: Primary key of the invoice.

    Returns:
        The form, a redirect to the draft, or the detail page for an invoice that is not a draft.
    """
    principal = _writer(request)
    invoice = get_object_or_404(list_invoices(principal).select_related("customer"), pk=pk)
    if not _is_draft(invoice):
        return _refuse(request, invoice)
    return _editor(request, principal, invoice)


@tenant_required
@require_POST
def invoice_line_add(request: HttpRequest) -> HttpResponse:
    """Return one new empty row, numbered after the rows the page already has.

    Args:
        request: Current request, which carries the form so far.

    Returns:
        The row.
    """
    principal = _writer(request)
    products = list_products(principal).order_by("name")
    rates = list_tax_rates(principal).order_by("name")
    index = max(row_indexes(request.POST), default=-1) + 1
    return render(
        request, "web/_invoice_line.html", {"line": LineForm(None, index, products, rates)}
    )


@tenant_required
@require_POST
def invoice_totals(request: HttpRequest) -> HttpResponse:
    """Return the totals block for the rows of the form, so the page can update while typing.

    Args:
        request: Current request, which carries the form so far.

    Returns:
        The totals fragment; it says so instead of failing while a row is incomplete.
    """
    principal = _writer(request)
    products = list_products(principal).order_by("name")
    rates = list_tax_rates(principal).order_by("name")
    lines = bound_lines(request.POST, products, rates)
    context = _totals(principal, lines, request.POST.get("currency", ""))
    return render(request, "web/_invoice_totals.html", context)


@tenant_required
@require_POST
def invoice_delete(request: HttpRequest, pk: uuid.UUID) -> HttpResponse:
    """Delete a draft invoice with its lines.

    Args:
        request: Current request.
        pk: Primary key of the invoice.

    Returns:
        A redirect to the list, or to the detail page for an invoice that is not a draft.
    """
    principal = _writer(request)
    invoice = get_object_or_404(list_invoices(principal), pk=pk)
    if not _is_draft(invoice):
        return _refuse(request, invoice)
    try:
        delete_draft(principal, invoice)
    except InvalidTransition:
        return _refuse(request, invoice)
    messages.success(request, "The draft was deleted.")
    return _go(request, reverse("web:invoices"))
