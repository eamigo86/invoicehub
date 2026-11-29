"""Views of the bank pages: accounts, statement uploads, imports and reconciliation runs.

They only call the services. Reading needs invoices:read; writing needs reconciliation:write.
"""

import uuid

from django.conf import settings
from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.dateformat import format as format_date
from django.views.decorators.http import require_http_methods, require_POST

from reconciliation.models import BankAccount
from reconciliation.services import (
    create_import,
    list_bank_accounts,
    list_reconciliation_runs,
    list_statement_imports,
    run_reconciliation,
    save_bank_account,
)
from tenancy.permissions import Permission, Principal, has_permission, request_principal
from web.editor import _go
from web.forms import BankAccountForm, StatementUploadForm
from web.views import _is_htmx, tenant_required

IMPORTS_SHOWN = 25
"""Imports listed on the bank page, newest first."""


def _writer(request: HttpRequest) -> Principal:
    """Return the principal of a request that may change bank data.

    Args:
        request: Current request.

    Returns:
        The principal.

    Raises:
        PermissionDenied: When the member may not write reconciliation data.
    """
    principal = request_principal(request)
    if principal is None or not has_permission(principal, Permission.RECONCILIATION_WRITE):
        raise PermissionDenied
    return principal


def _page(
    request: HttpRequest,
    *,
    status: int = 200,
    upload_account: uuid.UUID | None = None,
    upload_errors: list[str] | None = None,
) -> HttpResponse:
    """Render the bank page: the accounts with their upload forms, and the latest imports.

    Args:
        request: Current request.
        status: HTTP status of the response.
        upload_account: Account whose upload was refused, if any.
        upload_errors: Reasons the upload was refused, shown beside that account.

    Returns:
        The page.
    """
    principal = request_principal(request)
    imports = list_statement_imports(principal).select_related("bank_account")
    context = {
        "accounts": list_bank_accounts(principal).order_by("name"),
        "imports": imports.order_by("-created_at", "-pk")[:IMPORTS_SHOWN],
        "can_write": has_permission(principal, Permission.RECONCILIATION_WRITE),
        "upload_account": upload_account,
        "upload_errors": upload_errors or [],
    }
    return render(request, "web/bank_accounts.html", context, status=status)


@tenant_required
def bank_accounts(request: HttpRequest) -> HttpResponse:
    """List the bank accounts and the latest statement imports of the active tenant.

    Args:
        request: Current request of a signed-in user with an active tenant.

    Returns:
        The page.
    """
    return _page(request)


def _form(request: HttpRequest, pk: uuid.UUID | None = None) -> HttpResponse:
    """Show, validate and save the create or edit form of a bank account.

    Args:
        request: Current request.
        pk: Primary key of the account to edit, or None to create one.

    Returns:
        The form with status 200 or 422, or a redirect to the bank page after a save.
    """
    principal = _writer(request)
    row = None if pk is None else get_object_or_404(list_bank_accounts(principal), pk=pk)
    status = 200
    if request.method == "POST":
        form = BankAccountForm(request.POST, instance=row)
        if form.is_valid():
            try:
                saved = save_bank_account(principal, form.save(commit=False))
            except ValidationError as error:
                form.apply_service_errors(error)
            else:
                messages.success(request, f"{saved} was saved.")
                return redirect("web:bank_accounts")
        status = 422
    else:
        form = BankAccountForm(instance=row)
    action = reverse(
        "web:bank_account_new" if row is None else "web:bank_account_edit",
        args=[] if row is None else [row.pk],
    )
    context = {
        "form": form,
        "action": action,
        "heading": "New bank account" if row is None else f"Edit {row}",
    }
    return render(request, "web/bank_account_form.html", context, status=status)


@tenant_required
@require_http_methods(["GET", "POST"])
def bank_account_new(request: HttpRequest) -> HttpResponse:
    """Show the new bank account form and create the account.

    Args:
        request: Current request.

    Returns:
        The form, or a redirect after a save.
    """
    return _form(request)


@tenant_required
@require_http_methods(["GET", "POST"])
def bank_account_edit(request: HttpRequest, pk: uuid.UUID) -> HttpResponse:
    """Show the edit form of a bank account and save it.

    Args:
        request: Current request.
        pk: Primary key of the account.

    Returns:
        The form, or a redirect after a save.
    """
    return _form(request, pk)


@tenant_required
@require_POST
def bank_account_upload(request: HttpRequest, pk: uuid.UUID) -> HttpResponse:
    """Upload a bank statement for an account and queue its import.

    Args:
        request: Current request, which carries the file.
        pk: Primary key of the account.

    Returns:
        A redirect to the bank page, where the import polls its status, or the page again
        with status 422 and the reasons when the file is refused.

    Raises:
        Http404: When the account no longer exists.
    """
    principal = _writer(request)
    account = get_object_or_404(list_bank_accounts(principal), pk=pk)
    form = StatementUploadForm(request.POST, request.FILES)
    if form.is_valid():
        started = timezone.now()
        try:
            stored = create_import(principal, account, form.cleaned_data["file"].read())
        except BankAccount.DoesNotExist:
            raise Http404 from None
        except ValidationError as error:
            form.add_error("file", error)
        else:
            if stored.created_at < started:
                when = format_date(timezone.localtime(stored.created_at), "M j, Y H:i T")
                message = (
                    f"This statement was already uploaded to {account} on {when}. "
                    f"Its import is {stored.status}."
                )
            else:
                message = f"The statement was uploaded to {account}. Its import is {stored.status}."
            messages.success(request, message)
            return _go(request, reverse("web:bank_accounts"))
    reasons = [str(message) for errors in form.errors.values() for message in errors]
    return _page(request, status=422, upload_account=account.pk, upload_errors=reasons)


@tenant_required
def bank_import(request: HttpRequest, pk: uuid.UUID) -> HttpResponse:
    """Show the status of one statement import, which a pending row asks for every two seconds.

    Args:
        request: Current request of a signed-in user with an active tenant.
        pk: Primary key of the import.

    Returns:
        The row for HTMX, or a page that holds it.
    """
    rows = list_statement_imports(request_principal(request)).select_related("bank_account")
    row = get_object_or_404(rows, pk=pk)
    template = "web/_import_row.html" if _is_htmx(request) else "web/bank_import.html"
    return render(request, template, {"row": row, "imports": [row]})


@tenant_required
def bank_runs(request: HttpRequest) -> HttpResponse:
    """List the reconciliation runs of the active tenant and offer to start one.

    Args:
        request: Current request of a signed-in user with an active tenant.

    Returns:
        The page.
    """
    principal = request_principal(request)
    context = {
        "runs": list_reconciliation_runs(principal).order_by("-created_at", "-pk"),
        "can_write": has_permission(principal, Permission.RECONCILIATION_WRITE),
        "auto_apply": settings.RECONCILIATION_AUTO_APPLY,
    }
    return render(request, "web/bank_runs.html", context)


@tenant_required
@require_POST
def bank_run_start(request: HttpRequest) -> HttpResponse:
    """Request a reconciliation run, or go to the one that is already pending.

    Args:
        request: Current request.

    Returns:
        A redirect to the page of the run, which polls its status.
    """
    run = run_reconciliation(_writer(request))
    return _go(request, reverse("web:bank_run", args=[run.pk]))


@tenant_required
def bank_run(request: HttpRequest, pk: uuid.UUID) -> HttpResponse:
    """Show the status and the counts of one run, which a pending run asks for every two seconds.

    Args:
        request: Current request of a signed-in user with an active tenant.
        pk: Primary key of the run.

    Returns:
        The status block for HTMX, or a page that holds it.
    """
    run = get_object_or_404(list_reconciliation_runs(request_principal(request)), pk=pk)
    counts = [
        ("Transactions considered", run.transactions_considered),
        ("Invoices considered", run.invoices_considered),
        ("Auto matches", run.auto_count),
        ("Applied", run.applied_count),
        ("Suggested", run.suggested_count),
        ("Ambiguous", run.ambiguous_count),
        ("Unmatched transactions", run.unmatched_transactions),
        ("Unmatched invoices", run.unmatched_invoices),
    ]
    context = {"run": run, "counts": counts, "auto_apply": settings.RECONCILIATION_AUTO_APPLY}
    template = "web/_run_status.html" if _is_htmx(request) else "web/bank_run.html"
    return render(request, template, context)
