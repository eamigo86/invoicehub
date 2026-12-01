"""Views that draft an invoice from free text with the assistant. They only call the services."""

from typing import Any

from django.conf import settings
from django.db import transaction
from django.http import HttpRequest, HttpResponse
from django.shortcuts import render
from django.views.decorators.http import require_http_methods

from assistant.drafts import DraftInvoice, draft_from_text
from assistant.llm import BudgetExceeded, LLMError, OpenRouterClient
from assistant.services import budget_spent
from billing.models import Customer
from billing.services import list_customers
from web.forms import AiDraftForm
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


def _review(request: HttpRequest, principal: Any, draft: DraftInvoice) -> HttpResponse:
    """Show the draft the model proposed, with the customer it seems to mean.

    Args:
        request: Current request.
        principal: Acting principal, who may write invoices.
        draft: Draft that passed schema validation.

    Returns:
        The review page or fragment.
    """
    # Row-Level Security shows no rows outside a transaction, and this view runs in none.
    with transaction.atomic():
        customers = list(list_customers(principal).order_by("name"))
    return _render(request, draft=draft, match=_match(customers, draft.customer_name))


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
