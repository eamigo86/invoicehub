"""Views of the review queue: the proposals that wait for a decision, and what to do with them.

They only call the services. Reading needs invoices:read; each action needs what its service
checks, so a viewer sees the queue and gets a 403 on every action.
"""

import uuid
from collections.abc import Callable
from typing import Any

from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.views.decorators.http import require_http_methods, require_POST

from billing.models import Invoice
from billing.services import InvalidTransition, list_invoices
from reconciliation.models import MatchProposal
from reconciliation.services import (
    accept_proposal,
    list_match_proposals,
    reassign_proposal,
    reject_proposal,
    undo_proposal,
)
from tenancy.permissions import Permission, Principal, has_permission, request_principal
from web.ai import explain_notice
from web.editor import _go
from web.forms import ReassignForm
from web.views import _is_htmx, tenant_required

FILTERS = [("", "All"), *MatchProposal.EngineStatus.choices]
"""Engine status filters of the queue: every proposal, then one choice per engine status."""

DECIDE = (Permission.RECONCILIATION_WRITE, Permission.INVOICES_WRITE)
"""What a member needs to accept, reassign or undo; the services check the same pair."""


UNDOABLE = (MatchProposal.State.APPLIED, MatchProposal.State.REASSIGNED)
"""States whose bank payments an undo reverses."""


def _reviewer(request: HttpRequest, *needed: Permission) -> Principal:
    """Return the principal of a request that may take a review action.

    Args:
        request: Current request.
        *needed: Permissions the action requires.

    Returns:
        The principal.

    Raises:
        PermissionDenied: When the member lacks one of the permissions.
    """
    principal = request_principal(request)
    if principal is None or not all(has_permission(principal, one) for one in needed):
        raise PermissionDenied
    return principal


def _status(value: str | None) -> str:
    """Keep an engine status filter that exists and drop any other value.

    Args:
        value: Value of the status parameter, if any.

    Returns:
        The engine status, or an empty string for every proposal.
    """
    return value if value in MatchProposal.EngineStatus.values else ""


def _queue(request: HttpRequest, status: str) -> HttpResponse:
    """Render the queue of pending proposals, as a fragment for HTMX or a whole page.

    Args:
        request: Current request.
        status: Engine status to filter by, or an empty string.

    Returns:
        The fragment or the page.
    """
    principal = request_principal(request)
    rows = list_match_proposals(principal).filter(state=MatchProposal.State.PENDING)
    if status:
        rows = rows.filter(engine_status=status)
    rows = rows.prefetch_related("transactions__bank_account", "invoices__customer")
    htmx = _is_htmx(request)
    context = {
        "proposals": rows.order_by("-created_at", "pk"),
        "status": status,
        "filters": FILTERS,
        "can_act": all(has_permission(principal, one) for one in DECIDE),
        "fragment": htmx,
    }
    return render(request, "web/_review_queue.html" if htmx else "web/review_queue.html", context)


@tenant_required
def review_queue(request: HttpRequest) -> HttpResponse:
    """List the proposals that wait for review, filtered by engine status when asked.

    Args:
        request: Current request of a signed-in user with an active tenant.

    Returns:
        The page, or the fragment for HTMX.
    """
    return _queue(request, _status(request.GET.get("status")))


def _parts(proposal: MatchProposal) -> list[tuple[str, str]]:
    """Label the score of each signal as the engine stored it.

    Args:
        proposal: Proposal whose breakdown is shown.

    Returns:
        Pairs such as Reference and 1.00, in the order stored.
    """
    return [
        (str(key).replace("_", " ").capitalize(), f"{float(value):.2f}")
        for key, value in proposal.breakdown.items()
    ]


@tenant_required
def review_proposal(request: HttpRequest, pk: uuid.UUID) -> HttpResponse:
    """Show one proposal with its score breakdown, its rows and its decision.

    Args:
        request: Current request of a signed-in user with an active tenant.
        pk: Primary key of the proposal.

    Returns:
        The page.
    """
    principal = request_principal(request)
    rows = list_match_proposals(principal).select_related("decided_by")
    proposal = get_object_or_404(
        rows.prefetch_related("transactions__bank_account", "invoices__customer"), pk=pk
    )
    first = next(iter(proposal.transactions.all()), None)
    can_act = all(has_permission(principal, one) for one in DECIDE)
    ambiguous = proposal.engine_status == MatchProposal.EngineStatus.AMBIGUOUS
    context = {
        "proposal": proposal,
        "parts": _parts(proposal),
        "currency": first.bank_account.currency if first else "",
        "can_act": can_act,
        "can_undo": can_act and proposal.state in UNDOABLE,
        "explain_notice": explain_notice() if ambiguous else "",
    }
    return render(request, "web/review_proposal.html", context)


def _decide(
    request: HttpRequest,
    pk: uuid.UUID,
    needed: tuple[Permission, ...],
    verb: str,
    service: Callable[[Principal, MatchProposal], Any],
) -> HttpResponse:
    """Run a review service on a proposal and answer in the way that suits the request.

    Args:
        request: Current request.
        pk: Primary key of the proposal.
        needed: Permissions the service requires.
        verb: What was done, as a past participle for the messages, such as accepted.
        service: Review service to call.

    Returns:
        The queue fragment for HTMX, or a redirect to the proposal page; a refusal of the
        service is a message.

    Raises:
        Http404: When the proposal is not one of the active tenant's, or vanished meanwhile.
    """
    principal = _reviewer(request, *needed)
    proposal = get_object_or_404(list_match_proposals(principal), pk=pk)
    try:
        service(principal, proposal)
    except MatchProposal.DoesNotExist:
        raise Http404 from None
    except InvalidTransition as error:
        messages.error(request, f"The proposal could not be {verb}: {error}.")
    except ValidationError as error:
        messages.error(request, f"The proposal could not be {verb}: {' '.join(error.messages)}")
    else:
        messages.success(request, f"The proposal was {verb}.")
    if _is_htmx(request):
        return _queue(request, _status(request.POST.get("status")))
    return _go(request, reverse("web:review_proposal", args=[pk]))


@tenant_required
@require_POST
def review_accept(request: HttpRequest, pk: uuid.UUID) -> HttpResponse:
    """Accept a pending proposal, which records the bank payments.

    Args:
        request: Current request.
        pk: Primary key of the proposal.

    Returns:
        The updated queue for HTMX, or a redirect to the proposal.
    """
    return _decide(request, pk, DECIDE, "accepted", accept_proposal)


@tenant_required
@require_POST
def review_reject(request: HttpRequest, pk: uuid.UUID) -> HttpResponse:
    """Reject a pending proposal, which frees its rows for the next run.

    Args:
        request: Current request.
        pk: Primary key of the proposal.

    Returns:
        The updated queue for HTMX, or a redirect to the proposal.
    """
    return _decide(request, pk, (Permission.RECONCILIATION_WRITE,), "rejected", reject_proposal)


@tenant_required
@require_POST
def review_undo(request: HttpRequest, pk: uuid.UUID) -> HttpResponse:
    """Undo an applied or reassigned proposal, which reverses its bank payments.

    Args:
        request: Current request.
        pk: Primary key of the proposal.

    Returns:
        The updated queue for HTMX, or a redirect to the proposal.
    """
    return _decide(request, pk, DECIDE, "undone", undo_proposal)


@tenant_required
@require_http_methods(["GET", "POST"])
def review_reassign(request: HttpRequest, pk: uuid.UUID) -> HttpResponse:
    """Choose other invoices for the bank transactions of a pending proposal and pay them.

    Args:
        request: Current request.
        pk: Primary key of the proposal.

    Returns:
        The form, with status 422 when the choice or the service is refused; a redirect to the
        proposal after the reassignment, or when it is no longer pending.

    Raises:
        Http404: When the proposal is not one of the active tenant's, or vanished meanwhile.
    """
    principal = _reviewer(request, *DECIDE)
    rows = list_match_proposals(principal).prefetch_related(
        "transactions__bank_account", "invoices__customer"
    )
    proposal = get_object_or_404(rows, pk=pk)
    detail = reverse("web:review_proposal", args=[pk])
    if proposal.state != MatchProposal.State.PENDING:
        messages.error(request, "Only a pending proposal can be reassigned.")
        return _go(request, detail)
    posted = request.method == "POST"
    form = ReassignForm(request.POST if posted else None, list_invoices(principal))
    if posted and form.is_valid():
        try:
            reassign_proposal(principal, proposal, list(form.cleaned_data["invoices"]))
        except MatchProposal.DoesNotExist:
            raise Http404 from None
        except Invoice.DoesNotExist:
            form.add_error(None, "An invoice was not found.")
        except InvalidTransition as error:
            messages.error(request, f"The proposal could not be reassigned: {error}.")
            return _go(request, detail)
        except ValidationError as error:
            for message in error.messages:
                form.add_error(None, message)
        else:
            messages.success(request, "The proposal was reassigned.")
            return _go(request, detail)
    context = {"proposal": proposal, "form": form}
    return render(request, "web/review_reassign.html", context, status=422 if posted else 200)
