"""Views that use the assistant: drafting an invoice from free text and answering questions.

They only call the services.
"""

import uuid
from typing import Any
from zoneinfo import ZoneInfo

from django.conf import settings
from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_http_methods, require_POST
from pydantic import ValidationError

from assistant.drafts import DraftInvoice, draft_from_text
from assistant.explanations import explain_ambiguous_match
from assistant.llm import BudgetExceeded, LLMError, OpenRouterClient
from assistant.questions import answer_question, citations
from assistant.reminders import draft_reminder
from assistant.services import budget_spent
from assistant.suggestions import suggest_for_line
from assistant.tools import ToolError, call_tool
from billing.models import Customer, Reminder
from billing.services import (
    InvalidTransition,
    list_customers,
    list_invoices,
    list_overdue_invoices,
    list_reminders,
    save_reminder,
    send_reminder,
)
from reconciliation.services import list_match_proposals
from tenancy.models import Tenant
from tenancy.permissions import Permission, Principal, has_permission, request_principal
from web.editor import _go
from web.forms import MAX_DESCRIPTION, AiAskForm, AiConfirmForm, AiDraftForm, ReminderForm
from web.views import _is_htmx, _writer, tenant_required

NOT_SET_UP = "AI drafting is not set up. Ask an administrator to configure OPENROUTER_API_KEY."
BUDGET_SPENT = (
    "This month's AI budget is spent. AI drafting is back next month; "
    "everything else works as usual."
)
FAILED = "The assistant could not draft this invoice. Try again, or create the draft by hand."
ASK_NOT_SET_UP = "AI answers are not set up. Ask an administrator to configure OPENROUTER_API_KEY."
ASK_BUDGET_SPENT = (
    "This month's AI budget is spent. AI answers are back next month; "
    "everything else works as usual."
)
ASK_FAILED = "The assistant could not answer this question. Try again, or ask it another way."
SUGGEST_BUDGET_SPENT = "AI suggestions are paused: this month's AI budget is spent."
REMINDER_NOT_SET_UP = (
    "AI reminders are not set up. Ask an administrator to configure OPENROUTER_API_KEY."
)
REMINDER_BUDGET_SPENT = (
    "This month's AI budget is spent. AI reminders are back next month; "
    "everything else works as usual."
)
REMINDER_FAILED = "The assistant could not draft this reminder. Try again in a moment."
NOT_OVERDUE = "Only an overdue invoice can get a reminder."
EXPLAIN_NOT_SET_UP = (
    "AI explanations are not set up. Ask an administrator to configure OPENROUTER_API_KEY."
)
EXPLAIN_BUDGET_SPENT = (
    "This month's AI budget is spent. AI explanations are back next month; "
    "everything else works as usual."
)
EXPLAIN_FAILED = "The assistant could not explain this match. Try again in a moment."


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


def _ask(request: HttpRequest, status: int = 200, **context: Any) -> HttpResponse:
    """Render the question page, as a fragment for HTMX or as a page otherwise.

    Args:
        request: Current request.
        status: HTTP status of the response.
        **context: Template context: a notice, a form, the question and the answer.

    Returns:
        The response.
    """
    template = "web/_ai_ask.html" if _is_htmx(request) else "web/ai_ask.html"
    return render(request, template, context, status=status)


def _reader(request: HttpRequest) -> Principal:
    """Return the principal of a request that may read invoicing data.

    Args:
        request: Current request.

    Returns:
        The principal.

    Raises:
        PermissionDenied: When the member may not read invoices.
    """
    principal = request_principal(request)
    if principal is None or not has_permission(principal, Permission.INVOICES_READ):
        raise PermissionDenied
    return principal


def _linked(principal: Principal, answer: str) -> list[tuple[str, str]]:
    """Split an answer into plain text and links to the invoices it cites.

    A cited reference becomes a link only when an invoice of the active tenant has it; an
    unknown reference stays plain text.

    Args:
        principal: Acting principal, whose read service finds the invoices.
        answer: Answer of the model.

    Returns:
        Pairs of a text and the address it links to, empty for plain text.
    """
    spans = citations(answer)
    wanted = {answer[start:end] for start, end in spans}
    rows = list_invoices(principal).filter(reference__in=wanted).values_list("reference", "pk")
    known = dict(rows)
    parts: list[tuple[str, str]] = []
    position = 0
    for start, end in spans:
        pk = known.get(answer[start:end])
        if pk is not None:
            url = reverse("web:invoice_detail", args=[pk])
            parts += [(answer[position:start], ""), (answer[start:end], url)]
            position = end
    return [*parts, (answer[position:], "")]


@transaction.non_atomic_requests
@tenant_required
@require_http_methods(["GET", "POST"])
def ai_ask(request: HttpRequest) -> HttpResponse:
    """Answer a question about the business from read-only tool calls.

    The view opts out of the request transaction because the model client keeps its usage
    rows in transactions of its own and refuses to run inside another. Every read of tenant
    data therefore opens an explicit atomic block here. Questions are single turn.

    Args:
        request: Current request of a member who may read invoices.

    Returns:
        The form, the answer with its citations, or a notice when the assistant is unavailable.
    """
    principal = _reader(request)
    if not settings.OPENROUTER_API_KEY:
        return _ask(request, notice=ASK_NOT_SET_UP)
    with transaction.atomic():
        spent = budget_spent()
        zone = ZoneInfo(Tenant.objects.get(pk=principal.tenant_id).timezone)
    if spent:
        return _ask(request, notice=ASK_BUDGET_SPENT)
    if request.method == "GET":
        return _ask(request, form=AiAskForm())
    form = AiAskForm(request.POST)
    if not form.is_valid():
        return _ask(request, 422, form=form)
    question = form.cleaned_data["question"]
    try:
        answer = answer_question(
            question,
            OpenRouterClient(principal),
            today=timezone.localdate(timezone=zone),
            model=settings.LLM_CAPABLE_MODEL,
        )
    except BudgetExceeded:
        return _ask(request, notice=ASK_BUDGET_SPENT)
    except LLMError:
        answer = ""
    if not answer.strip():
        form.add_error(None, ASK_FAILED)
        return _ask(request, 422, form=form)
    with transaction.atomic():
        parts = _linked(principal, answer)
    return _ask(request, form=AiAskForm(), question=question, parts=parts)


@transaction.non_atomic_requests
@tenant_required
@require_POST
def ai_line_suggest(request: HttpRequest, index: int) -> HttpResponse:
    """Suggest a product and tax rates for the description typed in one invoice line.

    The view opts out of the request transaction because the model client keeps its usage
    rows in transactions of its own and refuses to run inside another. A suggestion changes
    nothing and records no audit event; the user applies it from the editor, which saves
    nothing either. The model is not asked without a key, for short text or for text longer
    than the description field allows.

    Args:
        request: Current request of a member who may write invoices.
        index: Number of the row, which names the posted description field.

    Returns:
        The suggestion fragment, a short notice when the budget is spent, or an empty answer
        when there is nothing to suggest or the assistant is unavailable.
    """
    principal = _writer(request)
    text = request.POST.get(f"line-{index}-description", "")
    if not settings.OPENROUTER_API_KEY or len(text) > MAX_DESCRIPTION:
        return HttpResponse()
    with transaction.atomic():
        spent = budget_spent()
    if spent:
        return render(request, "web/_line_suggestion.html", {"notice": SUGGEST_BUDGET_SPENT})
    try:
        suggestion = suggest_for_line(principal, text, OpenRouterClient(principal))
    except BudgetExceeded:
        return render(request, "web/_line_suggestion.html", {"notice": SUGGEST_BUDGET_SPENT})
    except LLMError:
        return HttpResponse()
    if suggestion is None:
        return HttpResponse()
    return render(request, "web/_line_suggestion.html", {"suggestion": suggestion, "index": index})


def _reminder_new(request: HttpRequest, status: int = 200, **context: Any) -> HttpResponse:
    """Render the page that drafts a reminder, as a fragment for HTMX or as a page otherwise.

    Args:
        request: Current request.
        status: HTTP status of the response.
        **context: Template context: the invoice, its balance, a notice or an error.

    Returns:
        The response.
    """
    template = "web/_ai_reminder_new.html" if _is_htmx(request) else "web/ai_reminder_new.html"
    return render(request, template, context, status=status)


@transaction.non_atomic_requests
@tenant_required
@require_http_methods(["GET", "POST"])
def ai_reminder_new(request: HttpRequest, pk: uuid.UUID) -> HttpResponse:
    """Ask the assistant to draft a payment reminder for an overdue invoice.

    The view opts out of the request transaction because the model client keeps its usage
    rows in transactions of its own and refuses to run inside another. Every read of tenant
    data therefore opens an explicit atomic block here. Nothing is sent: the draft is stored
    and the user reviews it on the next page.

    Args:
        request: Current request of a member who may write invoices.
        pk: Primary key of the invoice to chase.

    Returns:
        The page, a redirect to the review of the new draft, or the page again with a notice or
        an error.
    """
    principal = _writer(request)
    with transaction.atomic():
        rows = list_overdue_invoices(principal).select_related("customer")
        overdue = rows.filter(pk=pk).first()
        invoice = overdue or get_object_or_404(
            list_invoices(principal).select_related("customer"), pk=pk
        )
        spent = budget_spent()
    context: dict[str, Any] = {"invoice": invoice, "overdue": overdue}
    if overdue is None:
        status = 200 if request.method == "GET" else 422
        return _reminder_new(request, status, notice=NOT_OVERDUE, **context)
    if not settings.OPENROUTER_API_KEY:
        return _reminder_new(request, notice=REMINDER_NOT_SET_UP, **context)
    if spent:
        return _reminder_new(request, notice=REMINDER_BUDGET_SPENT, **context)
    if request.method == "GET":
        return _reminder_new(request, **context)
    try:
        result = draft_reminder(principal, pk, OpenRouterClient(principal))
    except BudgetExceeded:
        return _reminder_new(request, notice=REMINDER_BUDGET_SPENT, **context)
    except ToolError as exc:
        return _reminder_new(request, 422, error=str(exc), **context)
    except LLMError:
        return _reminder_new(request, 422, error=REMINDER_FAILED, **context)
    return _go(request, reverse("web:ai_reminder", args=[result["id"]]))


def _reminder(
    request: HttpRequest, reminder: Reminder, form: ReminderForm | None = None, status: int = 200
) -> HttpResponse:
    """Render the review page of a reminder, as a fragment for HTMX or as a page otherwise.

    Args:
        request: Current request.
        reminder: Reminder with its invoice and email loaded.
        form: Form to show for a draft, for example one with errors; a fresh one by default.
        status: HTTP status of the response.

    Returns:
        The response.
    """
    emails = (reminder.invoice.customer_details or {}).get("emails", [])
    if reminder.email_id is None and form is None:
        form = ReminderForm(
            initial={
                "subject": reminder.subject,
                "body": reminder.body,
                "recipients": ", ".join(emails),
            }
        )
    context = {"reminder": reminder, "invoice": reminder.invoice, "form": form}
    template = "web/_ai_reminder.html" if _is_htmx(request) else "web/ai_reminder.html"
    return render(request, template, context, status=status)


@tenant_required
@require_http_methods(["GET", "POST"])
def ai_reminder(request: HttpRequest, pk: uuid.UUID) -> HttpResponse:
    """Review a reminder, edit its text and send it with an explicit click.

    A draft shows a form; a valid post saves the text and sends the email in one transaction,
    so a refused send leaves the draft as it was. A reminder that was already sent is shown
    read-only, and a post to it sends nothing again.

    Args:
        request: Current request of a member who may write invoices.
        pk: Primary key of the reminder.

    Returns:
        The page, a redirect to the invoice once the email is queued, or the page again with
        the errors.
    """
    principal = _writer(request)
    reminder = get_object_or_404(
        list_reminders(principal).select_related("invoice", "email"), pk=pk
    )
    invoice_page = reverse("web:invoice_detail", args=[reminder.invoice_id])
    if request.method == "GET":
        return _reminder(request, reminder)
    if reminder.email_id is not None:
        messages.info(request, "That reminder was already sent, so nothing was sent again.")
        return _go(request, invoice_page)
    form = ReminderForm(request.POST)
    if not form.is_valid():
        return _reminder(request, reminder, form, 422)
    data = form.cleaned_data
    reminder.subject, reminder.body = data["subject"], data["body"]
    try:
        with transaction.atomic():
            save_reminder(principal, reminder)
            send_reminder(principal, reminder, data["recipients"])
    except InvalidTransition as exc:
        form.add_error(None, f"The reminder could not be sent: {exc}.")
    except DjangoValidationError as exc:
        form.add_error(None, f"The reminder could not be sent: {' '.join(exc.messages)}")
    else:
        messages.success(request, "The reminder was queued.")
        return _go(request, invoice_page)
    return _reminder(request, reminder, form, 422)


def explain_notice() -> str:
    """Say why the assistant cannot explain a match right now, if it cannot.

    The caller must hold a transaction, because the budget is read from tenant data.

    Returns:
        A notice to show instead of the button, or an empty string when the assistant is
        available.
    """
    if not settings.OPENROUTER_API_KEY:
        return EXPLAIN_NOT_SET_UP
    return EXPLAIN_BUDGET_SPENT if budget_spent() else ""


@transaction.non_atomic_requests
@tenant_required
@require_POST
def ai_explain_match(request: HttpRequest, pk: uuid.UUID) -> HttpResponse:
    """Ask the assistant why the engine marked a match as ambiguous, and show the answer.

    The view opts out of the request transaction because the model client keeps its usage
    rows in transactions of its own and refuses to run inside another. Every read of tenant
    data therefore opens an explicit atomic block here, and the template only uses fields that
    were loaded in it. The explanation is read-only: applying the match stays a separate click.

    Args:
        request: Current request of a member who may read invoices.
        pk: Primary key of the match proposal.

    Returns:
        The explanation section as a fragment for HTMX or as a page otherwise, with a notice
        when the assistant is unavailable and status 422 for a match that cannot be explained or
        a failed model call.
    """
    principal = _reader(request)
    with transaction.atomic():
        proposal = get_object_or_404(list_match_proposals(principal), pk=pk)
        notice = explain_notice()
    template = "web/_ai_explanation.html" if _is_htmx(request) else "web/ai_explanation.html"
    context: dict[str, Any] = {"proposal": proposal, "notice": notice}
    status = 200
    if not notice:
        try:
            context["explanation"] = explain_ambiguous_match(
                principal, pk, OpenRouterClient(principal)
            )
        except BudgetExceeded:
            context["notice"] = EXPLAIN_BUDGET_SPENT
        except ToolError as exc:
            context["error"] = str(exc)
            status = 422
        except LLMError:
            context["error"] = EXPLAIN_FAILED
            status = 422
    return render(request, template, context, status=status)
