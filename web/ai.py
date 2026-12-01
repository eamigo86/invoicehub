"""Views that draft an invoice from free text with the assistant. They only call the services."""

from typing import Any

from django.conf import settings
from django.contrib import messages
from django.db import transaction
from django.http import HttpRequest, HttpResponse
from django.shortcuts import render
from django.urls import reverse
from django.views.decorators.http import require_http_methods, require_POST
from pydantic import ValidationError

from assistant.drafts import DraftInvoice, draft_from_text
from assistant.llm import BudgetExceeded, LLMError, OpenRouterClient
from assistant.services import budget_spent
from assistant.tools import ToolError, call_tool
from billing.models import Customer
from billing.services import list_customers
from tenancy.permissions import Principal
from web.editor import _go
from web.forms import AiConfirmForm, AiDraftForm
from web.views import _is_htmx, _writer, tenant_required

NOT_SET_UP = "AI drafting is not set up. Ask an administrator to configure OPENROUTER_API_KEY."
BUDGET_SPENT = (
    "This month's AI budget is spent. AI drafting is back next month; "
    "everything else works as usual."
)
FAILED = "The assistant could not draft this invoice. Try again, or create the draft by hand."


def _render(request: HttpRequest, status: int = 200, **context: Any) -> HttpResponse:
    """Render the draft page, as a fragment for HTMX or as a page otherwise.

    Args:
        request: Current request.
        status: HTTP status of the response.
        **context: Template context: a notice, a form or a reviewed draft.

    Returns:
        The response.
    """
    template = "web/_ai_draft.html" if _is_htmx(request) else "web/ai_draft.html"
    return render(request, template, context, status=status)


def _match(customers: list[Customer], name: str) -> Customer | None:
    """Find the customer a drafted name most likely means.

    Args:
        customers: Customers the member may read.
        name: Customer name as the model read it.

    Returns:
        The customer with exactly that name, ignoring case, or else the only customer whose
        name contains it; None when no customer or several customers fit.
    """
    wanted = name.strip().casefold()
    if not wanted:
        return None
    for customer in customers:
        if customer.name.casefold() == wanted:
            return customer
    partial = [customer for customer in customers if wanted in customer.name.casefold()]
    return partial[0] if len(partial) == 1 else None


def _review(
    request: HttpRequest,
    principal: Principal,
    draft: DraftInvoice,
    form: AiConfirmForm | None = None,
    status: int = 200,
) -> HttpResponse:
    """Show the draft the model proposed, with the customer it seems to mean.

    Args:
        request: Current request.
        principal: Acting principal, who may write invoices.
        draft: Draft that passed schema validation.
        form: Confirm form to show, for example one with errors; a fresh one by default.
        status: HTTP status of the response.

    Returns:
        The review page or fragment.
    """
    # Row-Level Security shows no rows outside a transaction, and the draft view runs in none,
    # so the customers are read and the page is rendered inside an explicit atomic block.
    with transaction.atomic():
        rows = list_customers(principal).order_by("name")
        customers = list(rows)
        match = _match(customers, draft.customer_name)
        form = form or AiConfirmForm(None, rows, initial={"customer": match})
        return _render(request, status, draft=draft, match=match, customers=customers, confirm=form)


def _pending(request: HttpRequest, principal: Principal) -> DraftInvoice | None:
    """Restore the draft that waits in the session for the active tenant.

    Args:
        request: Current request.
        principal: Acting principal.

    Returns:
        The draft, or None when none waits, it was reviewed under another tenant, or what the
        session holds is not a valid draft.
    """
    pending = request.session.get("ai_draft")
    if not isinstance(pending, dict) or pending.get("tenant_id") != str(principal.tenant_id):
        return None
    try:
        return DraftInvoice.model_validate(pending.get("draft"))
    except ValidationError:
        return None


@transaction.non_atomic_requests
@tenant_required
@require_http_methods(["GET", "POST"])
def ai_draft(request: HttpRequest) -> HttpResponse:
    """Ask for a free-text request and show the invoice draft the assistant proposes.

    The view opts out of the request transaction because the model client keeps its usage
    rows in transactions of its own and refuses to run inside another. Every read of tenant
    data therefore opens an explicit atomic block here.

    Args:
        request: Current request of a member who may write invoices.

    Returns:
        The form, the review of the draft, or a notice when the assistant is unavailable.
    """
    principal = _writer(request)
    if not settings.OPENROUTER_API_KEY:
        return _render(request, notice=NOT_SET_UP)
    with transaction.atomic():
        spent = budget_spent()
    if spent:
        return _render(request, notice=BUDGET_SPENT)
    if request.method == "GET":
        return _render(request, form=AiDraftForm())
    form = AiDraftForm(request.POST)
    if not form.is_valid():
        return _render(request, 422, form=form)
    try:
        draft = draft_from_text(form.cleaned_data["text"], OpenRouterClient(principal))
    except BudgetExceeded:
        return _render(request, notice=BUDGET_SPENT)
    except LLMError:
        form.add_error(None, FAILED)
        return _render(request, 422, form=form)
    # ponytail: one pending draft per session, keyed drafts if users need several tabs.
    request.session["ai_draft"] = {
        "tenant_id": str(principal.tenant_id),
        "draft": draft.model_dump(mode="json"),
    }
    return _review(request, principal, draft)


@tenant_required
@require_POST
def ai_draft_confirm(request: HttpRequest) -> HttpResponse:
    """Create the draft invoice from the reviewed AI draft, for the customer the user chose.

    The invoice is created through the same tool the assistant uses, so it is a draft that
    the audit log attributes to the assistant acting for the user. Nothing is issued or sent.

    Args:
        request: Current request of a member who may write invoices.

    Returns:
        A redirect to the new draft, or the review again with the errors.
    """
    principal = _writer(request)
    draft = _pending(request, principal)
    if draft is None:
        messages.error(request, "That AI draft is no longer available. Paste the text again.")
        return _go(request, reverse("web:ai_draft"))
    form = AiConfirmForm(request.POST, list_customers(principal).order_by("name"))
    if not form.is_valid():
        return _review(request, principal, draft, form, 422)
    arguments = {
        "customer_id": form.cleaned_data["customer"].pk,
        "lines": [
            {
                "description": line.description,
                "quantity": line.quantity,
                "unit_price_cents": line.unit_price_minor,
            }
            for line in draft.lines
        ],
    }
    try:
        result = call_tool(principal, "create_draft_invoice", arguments)
    except ToolError as exc:
        form.add_error(None, str(exc))
        return _review(request, principal, draft, form, 422)
    del request.session["ai_draft"]
    messages.success(request, "The AI draft was saved. Review it before issuing.")
    return _go(request, reverse("web:invoice_detail", args=[result["id"]]))
