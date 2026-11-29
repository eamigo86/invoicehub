"""Views of the bank pages: accounts, statement uploads and the import status.

They only call the services. Reading needs invoices:read; writing needs reconciliation:write.
"""

import uuid

from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_http_methods, require_POST

from reconciliation.models import BankAccount
from reconciliation.services import (
    create_import,
    list_bank_accounts,
    list_statement_imports,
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
        try:
            stored = create_import(principal, account, form.cleaned_data["file"].read())
        except BankAccount.DoesNotExist:
            raise Http404 from None
        except ValidationError as error:
            form.add_error("file", error)
        else:
            messages.success(
                request,
                f"The statement was uploaded to {account}. Its import is {stored.status}.",
            )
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
