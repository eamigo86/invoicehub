"""Views of the invoice actions. They only call the services."""

import uuid
from collections.abc import Callable
from typing import Any

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404
from django.urls import reverse
from django.views.decorators.http import require_POST

from billing.models import Invoice
from billing.services import InvalidTransition, issue_invoice, list_invoices, send_invoice
from tenancy.permissions import Principal
from web.editor import _go
from web.forms import SendForm
from web.views import _writer, tenant_required


def _target(request: HttpRequest, pk: uuid.UUID) -> tuple[Principal, Invoice]:
    """Check that the member may write and find the invoice among the ones of the active tenant.

    Args:
        request: Current request.
        pk: Primary key of the invoice.

    Returns:
        The principal and the invoice; an id of another tenant is a 404, a read-only member a 403.
    """
    principal = _writer(request)
    return principal, get_object_or_404(list_invoices(principal), pk=pk)


def _perform(request: HttpRequest, verb: str, call: Callable[[], Any]) -> Any | None:
    """Run a service call and turn its refusals into a message.

    Args:
        request: Current request.
        verb: What was attempted, as a past participle for the message, such as issued.
        call: The service call.

    Returns:
        What the service returned, or None when it refused and a message was added.

    Raises:
        Http404: When the invoice no longer exists.
    """
    try:
        return call()
    except Invoice.DoesNotExist:
        raise Http404 from None
    except InvalidTransition as error:
        messages.error(request, f"The invoice could not be {verb}: {error}.")
    except ValidationError as error:
        messages.error(request, f"The invoice could not be {verb}: {' '.join(error.messages)}")
    return None


def _detail(request: HttpRequest, invoice: Invoice) -> HttpResponse:
    """Go to the page of an invoice.

    Args:
        request: Current request.
        invoice: Invoice to show.

    Returns:
        The redirect, in the way that suits the request.
    """
    return _go(request, reverse("web:invoice_detail", args=[invoice.pk]))


@tenant_required
@require_POST
def invoice_issue(request: HttpRequest, pk: uuid.UUID) -> HttpResponse:
    """Issue a draft invoice or credit note.

    Args:
        request: Current request.
        pk: Primary key of the draft.

    Returns:
        A redirect to the detail page, with a message that says what happened.
    """
    principal, invoice = _target(request, pk)
    issued = _perform(request, "issued", lambda: issue_invoice(principal, invoice))
    if issued is not None:
        messages.success(request, f"The invoice was issued as {issued.reference}.")
    return _detail(request, invoice)


@tenant_required
@require_POST
def invoice_send(request: HttpRequest, pk: uuid.UUID) -> HttpResponse:
    """Ask for an issued invoice to be emailed, once per key of the form.

    Args:
        request: Current request, which carries the key and the recipients.
        pk: Primary key of the invoice.

    Returns:
        A redirect to the detail page, with a message that says what happened.
    """
    principal, invoice = _target(request, pk)
    form = SendForm(request.POST)
    if not form.is_valid():
        reason = " ".join(str(message) for errors in form.errors.values() for message in errors)
        messages.error(request, f"The invoice could not be sent: {reason}")
        return _detail(request, invoice)
    data = form.cleaned_data
    sent = _perform(
        request,
        "sent",
        lambda: send_invoice(principal, invoice, data["key"], data["recipients"]),
    )
    if sent is not None:
        messages.success(request, "The email was queued.")
    return _detail(request, invoice)
