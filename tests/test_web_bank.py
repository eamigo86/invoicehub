"""The bank pages of the tenant UI: accounts, statement uploads and the import status."""

import uuid
from typing import Any
from unittest.mock import MagicMock

import pytest
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client
from django.urls import reverse

from reconciliation.models import BankAccount, BankStatementImport
from tenancy.context import tenant_context
from tenancy.models import Tenant
from tests.test_tenant_selection import text
from tests.test_web_customers import HTMX, viewer_signed_in
from tests.test_web_dashboard import signed_in

pytestmark = pytest.mark.django_db(transaction=True)

CSV = b"Date,Amount,Memo\n01/31/2026,1000.00,Rent\n"
ACCOUNT = {
    "name": "Wells",
    "account_identifier": "9876",
    "currency": "USD",
    "date_column": "Date",
    "amount_column": "Amount",
    "description_column": "Memo",
    "payer_column": "",
    "date_format": "%m/%d/%Y",
}


def make_account(tenant: Tenant, name: str = "Chase") -> BankAccount:
    """Create a bank account in a tenant.

    Args:
        tenant: Tenant that owns the account.
        name: Account name.

    Returns:
        The account.
    """
    with tenant_context(tenant.pk):
        account: BankAccount = BankAccount.objects.create(
            name=name,
            account_identifier="1234",
            date_column="Date",
            amount_column="Amount",
            description_column="Memo",
        )
    return account


def make_import(
    tenant: Tenant, account: BankAccount, status: str = "pending", **fields: Any
) -> BankStatementImport:
    """Create a statement import in a tenant.

    Args:
        tenant: Tenant that owns the import.
        account: Account of the import.
        status: Import status.
        **fields: Further field values, such as the counters.

    Returns:
        The import.
    """
    with tenant_context(tenant.pk):
        row: BankStatementImport = BankStatementImport.objects.create(
            bank_account=account,
            file_sha256=f"{BankStatementImport.objects.count():064d}",
            mapping={},
            status=status,
            **fields,
        )
    return row


def upload_url(account: BankAccount) -> str:
    """Build the upload URL of an account.

    Args:
        account: Account to upload into.

    Returns:
        The URL path.
    """
    return f"/bank/{account.pk}/upload/"


def csv_file(content: bytes = CSV, name: str = "statement.csv") -> SimpleUploadedFile:
    """Wrap bytes as an uploaded file.

    Args:
        content: File content.
        name: File name.

    Returns:
        The uploaded file.
    """
    return SimpleUploadedFile(name, content, "text/csv")


def imports(tenant: Tenant) -> list[BankStatementImport]:
    """List the imports of a tenant.

    Args:
        tenant: Tenant to read.

    Returns:
        The imports, oldest first.
    """
    with tenant_context(tenant.pk):
        return list(BankStatementImport.objects.order_by("created_at"))


def test_the_urls_sit_under_bank() -> None:
    """The bank routes have stable names and paths."""
    key = uuid.uuid4()
    assert reverse("web:bank_accounts") == "/bank/"
    assert reverse("web:bank_account_new") == "/bank/new/"
    assert reverse("web:bank_account_edit", args=[key]) == f"/bank/{key}/edit/"
    assert reverse("web:bank_account_upload", args=[key]) == f"/bank/{key}/upload/"
    assert reverse("web:bank_import", args=[key]) == f"/bank/imports/{key}/"


def test_anonymous_visitors_are_sent_to_the_login(client: Client) -> None:
    """The bank pages need a signed-in user.

    Args:
        client: Django test client fixture.
    """
    response = client.get("/bank/")
    assert response.status_code == 302
    assert response.headers["Location"] == "/accounts/login/?next=/bank/"


def test_the_navigation_links_to_the_bank_page(client: Client) -> None:
    """Every page has a Bank link, and it is the current page on the bank pages.

    Args:
        client: Django test client fixture.
    """
    signed_in(client)
    assert 'href="/bank/"' in text(client.get("/"))
    body = text(client.get("/bank/"))
    assert 'href="/bank/" aria-current="page"' in body


def test_the_page_says_so_when_there_are_no_accounts_or_imports(client: Client) -> None:
    """A new tenant sees how to start.

    Args:
        client: Django test client fixture.
    """
    signed_in(client)
    body = text(client.get("/bank/"))
    assert "No bank accounts yet" in body
    assert "No statements uploaded yet" in body
    assert "New bank account" in body


def test_the_page_lists_accounts_with_an_upload_form_and_the_imports(client: Client) -> None:
    """Each account has its own upload form and the latest imports show their counters.

    Args:
        client: Django test client fixture.
    """
    tenant, _ = signed_in(client)
    account = make_account(tenant)
    make_import(tenant, account, "completed", rows_read=5, duplicates=2, imported=3)
    make_import(tenant, account, "failed", error="row 2: bad amount")
    body = text(client.get("/bank/"))
    assert "Chase" in body
    assert 'enctype="multipart/form-data"' in body
    assert f'action="{upload_url(account)}"' in body
    assert f'href="/bank/{account.pk}/edit/"' in body
    assert "Completed" in body
    assert "row 2: bad amount" in body


def test_creating_an_account_saves_it_and_goes_back_to_the_list(client: Client) -> None:
    """A valid form stores the account in the active tenant.

    Args:
        client: Django test client fixture.
    """
    tenant, _ = signed_in(client)
    assert client.get("/bank/new/").status_code == 200
    response = client.post("/bank/new/", ACCOUNT)
    assert response.status_code == 302
    assert response.headers["Location"] == "/bank/"
    with tenant_context(tenant.pk):
        saved = BankAccount.objects.get()
    assert (saved.name, saved.currency, saved.tenant_id) == ("Wells", "USD", tenant.pk)
    assert "Wells was saved." in text(client.get("/bank/"))


def test_an_invalid_account_is_refused_inline_with_422(client: Client) -> None:
    """A missing column shows an error on the form and stores nothing.

    Args:
        client: Django test client fixture.
    """
    tenant, _ = signed_in(client)
    response = client.post("/bank/new/", {**ACCOUNT, "date_column": ""})
    assert response.status_code == 422
    assert "This field is required." in text(response)
    with tenant_context(tenant.pk):
        assert BankAccount.objects.count() == 0


def test_a_duplicate_account_name_is_refused_on_the_name_field(client: Client) -> None:
    """The name is unique within the tenant, and the form says so.

    Args:
        client: Django test client fixture.
    """
    tenant, _ = signed_in(client)
    make_account(tenant, "Wells")
    response = client.post("/bank/new/", ACCOUNT)
    assert response.status_code == 422
    assert "A bank account with this name already exists." in text(response)


def test_a_service_refusal_is_shown_on_the_form(
    client: Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A ValidationError raised by the service lands on its field, or on the form.

    Args:
        client: Django test client fixture.
        monkeypatch: Pytest monkeypatch fixture.
    """
    signed_in(client)
    error = ValidationError({"date_format": ["Bad format."], "__all__": ["Nope."]})
    monkeypatch.setattr("web.bank.save_bank_account", MagicMock(side_effect=error))
    response = client.post("/bank/new/", ACCOUNT)
    body = text(response)
    assert response.status_code == 422
    assert "Bad format." in body
    assert "Nope." in body


def test_editing_an_account_prefills_and_saves_it(client: Client) -> None:
    """The edit form shows the stored values and a valid post updates the same row.

    Args:
        client: Django test client fixture.
    """
    tenant, _ = signed_in(client)
    account = make_account(tenant)
    url = f"/bank/{account.pk}/edit/"
    assert 'value="Chase"' in text(client.get(url))
    response = client.post(url, {**ACCOUNT, "name": "Chase Business"})
    assert response.status_code == 302
    with tenant_context(tenant.pk):
        assert BankAccount.objects.get().name == "Chase Business"
        assert BankAccount.objects.get().pk == account.pk


def test_renaming_an_account_to_its_own_name_is_not_a_duplicate(client: Client) -> None:
    """The duplicate check leaves out the row being edited.

    Args:
        client: Django test client fixture.
    """
    tenant, _ = signed_in(client)
    account = make_account(tenant, "Wells")
    assert client.post(f"/bank/{account.pk}/edit/", ACCOUNT).status_code == 302


def test_an_unknown_account_id_is_a_404(client: Client) -> None:
    """An id that matches no account of the tenant is not found.

    Args:
        client: Django test client fixture.
    """
    signed_in(client)
    missing = "00000000-0000-4000-8000-000000000000"
    assert client.get(f"/bank/{missing}/edit/").status_code == 404
    assert client.post(f"/bank/{missing}/upload/", {"file": csv_file()}).status_code == 404
    assert client.get(f"/bank/imports/{missing}/").status_code == 404


def test_uploading_a_statement_queues_one_pending_import(
    client: Client, enqueued_import: MagicMock
) -> None:
    """A valid upload stores a pending import for the account and goes back to the list.

    Args:
        client: Django test client fixture.
        enqueued_import: Mock standing in for the import task delay.
    """
    tenant, _ = signed_in(client)
    account = make_account(tenant)
    response = client.post(upload_url(account), {"file": csv_file()})
    assert response.status_code == 302
    assert response.headers["Location"] == "/bank/"
    (stored,) = imports(tenant)
    assert stored.status == BankStatementImport.Status.PENDING
    assert stored.bank_account_id == account.pk
    enqueued_import.assert_called_once_with(str(tenant.pk), str(stored.pk))
    assert "The statement was uploaded" in text(client.get("/bank/"))


def test_uploading_with_htmx_redirects_with_a_header(client: Client) -> None:
    """HTMX is told to navigate instead of following a redirect.

    Args:
        client: Django test client fixture.
    """
    tenant, _ = signed_in(client)
    account = make_account(tenant)
    response = client.post(upload_url(account), {"file": csv_file()}, headers=HTMX)
    assert response.status_code == 200
    assert response.headers["HX-Redirect"] == "/bank/"


def test_uploading_the_same_file_twice_keeps_one_import(
    client: Client, enqueued_import: MagicMock
) -> None:
    """The service is idempotent per file, and so is the page.

    Args:
        client: Django test client fixture.
        enqueued_import: Mock standing in for the import task delay.
    """
    tenant, _ = signed_in(client)
    account = make_account(tenant)
    for _ in range(2):
        assert client.post(upload_url(account), {"file": csv_file()}).status_code == 302
    assert len(imports(tenant)) == 1
    enqueued_import.assert_called_once()


def test_uploading_the_same_file_again_says_it_was_already_uploaded(
    client: Client, enqueued_import: MagicMock
) -> None:
    """The first upload keeps the original message; the repeat names the earlier import.

    Args:
        client: Django test client fixture.
        enqueued_import: Mock standing in for the import task delay.
    """
    tenant, _ = signed_in(client)
    account = make_account(tenant)
    client.post(upload_url(account), {"file": csv_file()})
    first = text(client.get("/bank/"))
    assert "The statement was uploaded to" in first
    assert "already uploaded" not in first
    client.post(upload_url(account), {"file": csv_file()})
    again = text(client.get("/bank/"))
    assert "This statement was already uploaded to" in again
    assert "The statement was uploaded to" not in again


def test_a_missing_file_is_refused_inline_with_422(client: Client) -> None:
    """Posting no file shows the error beside the account and stores nothing.

    Args:
        client: Django test client fixture.
    """
    tenant, _ = signed_in(client)
    account = make_account(tenant)
    response = client.post(upload_url(account), {})
    assert response.status_code == 422
    assert "This field is required." in text(response)
    assert imports(tenant) == []


def test_an_empty_file_is_refused_inline_with_422(client: Client) -> None:
    """An empty file is refused like the admin refuses it.

    Args:
        client: Django test client fixture.
    """
    tenant, _ = signed_in(client)
    account = make_account(tenant)
    response = client.post(upload_url(account), {"file": csv_file(b"")})
    assert response.status_code == 422
    assert "The submitted file is empty." in text(response)
    assert imports(tenant) == []


def test_a_file_over_the_limit_is_refused_inline_with_422(
    client: Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The size limit of the service is the limit of the page, with the admin's message.

    Args:
        client: Django test client fixture.
        monkeypatch: Pytest monkeypatch fixture, used to shrink the limit.
    """
    tenant, _ = signed_in(client)
    account = make_account(tenant)
    monkeypatch.setattr("reconciliation.services.MAX_STATEMENT_BYTES", len(CSV) - 1)
    response = client.post(upload_url(account), {"file": csv_file()})
    assert response.status_code == 422
    assert f"The file is too large: the limit is {len(CSV) - 1} bytes." in text(response)
    assert imports(tenant) == []
    monkeypatch.setattr("reconciliation.services.MAX_STATEMENT_BYTES", len(CSV))
    assert client.post(upload_url(account), {"file": csv_file()}).status_code == 302


def test_a_service_refusal_of_the_upload_is_shown_with_422(
    client: Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A ValidationError from create_import is shown beside the account.

    Args:
        client: Django test client fixture.
        monkeypatch: Pytest monkeypatch fixture.
    """
    tenant, _ = signed_in(client)
    account = make_account(tenant)
    monkeypatch.setattr(
        "web.bank.create_import", MagicMock(side_effect=ValidationError("The file is odd."))
    )
    response = client.post(upload_url(account), {"file": csv_file()})
    assert response.status_code == 422
    assert "The file is odd." in text(response)


def test_an_account_that_vanishes_during_the_upload_is_a_404(
    client: Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The service not finding the account turns into a 404.

    Args:
        client: Django test client fixture.
        monkeypatch: Pytest monkeypatch fixture.
    """
    tenant, _ = signed_in(client)
    account = make_account(tenant)
    monkeypatch.setattr("web.bank.create_import", MagicMock(side_effect=BankAccount.DoesNotExist))
    assert client.post(upload_url(account), {"file": csv_file()}).status_code == 404


def test_the_upload_endpoint_takes_post_only(client: Client) -> None:
    """A GET to the upload URL is a 405.

    Args:
        client: Django test client fixture.
    """
    tenant, _ = signed_in(client)
    account = make_account(tenant)
    assert client.get(upload_url(account)).status_code == 405


def test_a_viewer_reads_the_page_but_cannot_write(client: Client) -> None:
    """A read-only member sees accounts and imports without forms; every write is a 403.

    Args:
        client: Django test client fixture.
    """
    tenant = viewer_signed_in(client)
    account = make_account(tenant)
    make_import(tenant, account, "completed")
    body = text(client.get("/bank/"))
    assert "Chase" in body
    assert "multipart" not in body
    assert "New bank account" not in body
    assert "/edit/" not in body
    assert client.get("/bank/new/").status_code == 403
    assert client.post("/bank/new/", ACCOUNT).status_code == 403
    assert client.post(f"/bank/{account.pk}/edit/", ACCOUNT).status_code == 403
    assert client.post(upload_url(account), {"file": csv_file()}).status_code == 403
    assert len(imports(tenant)) == 1


def test_a_pending_import_polls_its_own_status_every_two_seconds(client: Client) -> None:
    """The row of a pending import asks for its status again, and the page shows it.

    Args:
        client: Django test client fixture.
    """
    tenant, _ = signed_in(client)
    row = make_import(tenant, make_account(tenant))
    url = f"/bank/imports/{row.pk}/"
    page = text(client.get("/bank/"))
    assert f'hx-get="{url}"' in page
    assert 'hx-trigger="every 2s"' in page
    fragment = text(client.get(url, headers=HTMX))
    assert f'hx-get="{url}"' in fragment
    assert 'hx-trigger="every 2s"' in fragment
    assert "<html" not in fragment
    assert "Importing" in fragment


@pytest.mark.parametrize("status", ["completed", "failed"])
def test_a_finished_import_stops_polling(client: Client, status: str) -> None:
    """Completed and failed rows carry no trigger, so HTMX stops asking.

    Args:
        client: Django test client fixture.
        status: Final import status.
    """
    tenant, _ = signed_in(client)
    row = make_import(
        tenant, make_account(tenant), status, error="boom" if status == "failed" else ""
    )
    fragment = text(client.get(f"/bank/imports/{row.pk}/", headers=HTMX))
    assert "hx-trigger" not in fragment
    assert "hx-get" not in fragment
    assert ("boom" in fragment) is (status == "failed")
    assert "hx-trigger" not in text(client.get("/bank/"))


def test_the_import_status_without_htmx_is_a_page(client: Client) -> None:
    """Opening the status URL directly shows the row inside the layout.

    Args:
        client: Django test client fixture.
    """
    tenant, _ = signed_in(client)
    row = make_import(tenant, make_account(tenant), "completed", imported=3)
    response = client.get(f"/bank/imports/{row.pk}/")
    assert response.status_code == 200
    assert "<html" in text(response)
    assert "Chase" in text(response)
