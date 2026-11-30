"""The invoice actions of the tenant UI: issue and send, credit note and payment."""

from datetime import UTC, date, datetime
from typing import Any
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

import pytest
from django.core.exceptions import ValidationError
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from billing.models import Customer, Invoice, InvoiceEmail, Payment
from billing.services import draft_credit_note, send_invoice
from tenancy.context import tenant_context
from tenancy.models import Membership, Tenant
from tests.test_tenant_selection import text
from tests.test_web_customers import make_customer, viewer_signed_in
from tests.test_web_dashboard import owner_principal, signed_in
from tests.test_web_invoices import HTMX, UID, draft, issue

pytestmark = pytest.mark.django_db(transaction=True)


def detail_url(invoice: Invoice) -> str:
    """Build the detail URL of an invoice.

    Args:
        invoice: Invoice to open.

    Returns:
        The URL path.
    """
    return f"/invoices/{invoice.pk}/"


def reload(tenant: Tenant, invoice: Invoice) -> Invoice:
    """Read an invoice again.

    Args:
        tenant: Tenant that owns the invoice.
        invoice: Invoice to read.

    Returns:
        The stored row.
    """
    with tenant_context(tenant.pk):
        stored: Invoice = Invoice.objects.get(pk=invoice.pk)
    return stored


def sends(tenant: Tenant) -> list[InvoiceEmail]:
    """List the email requests of a tenant.

    Args:
        tenant: Tenant to read.

    Returns:
        The requests, oldest first.
    """
    with tenant_context(tenant.pk):
        return list(InvoiceEmail.objects.order_by("created_at"))


def page(client: Client, invoice: Invoice) -> str:
    """Fetch the detail page of an invoice.

    Args:
        client: Test client to ask with.
        invoice: Invoice to open.

    Returns:
        The page as text.
    """
    return text(client.get(detail_url(invoice)))


def test_the_action_urls_sit_under_the_invoice() -> None:
    """The issue and send endpoints have stable names and paths."""
    assert reverse("web:invoice_issue", args=[UID]) == f"/invoices/{UID}/issue/"
    assert reverse("web:invoice_send", args=[UID]) == f"/invoices/{UID}/send/"


def test_a_draft_shows_the_issue_button_to_a_writer(client: Client) -> None:
    """A draft of either kind offers Issue, and nothing else of the actions.

    Args:
        client: Django test client fixture.
    """
    tenant, user = signed_in(client)
    original = issue(tenant, user.pk, make_customer(tenant))
    with tenant_context(tenant.pk):
        note = draft_credit_note(owner_principal(tenant, user.pk), original)
    own = draft(tenant, user.pk, make_customer(tenant, "Initech"))
    for row in (own, note):
        body = page(client, row)
        assert f'action="/invoices/{row.pk}/issue/"' in body
        assert "Send by email" not in body


def test_issuing_numbers_the_draft_and_goes_back_to_the_detail(
    client: Client, enqueued: MagicMock
) -> None:
    """The POST issues the draft, queues the PDF and shows the new number in a message.

    Args:
        client: Django test client fixture.
        enqueued: Mock standing in for the PDF task delay.
    """
    tenant, user = signed_in(client)
    row = draft(tenant, user.pk, make_customer(tenant))
    response = client.post(f"/invoices/{row.pk}/issue/")
    assert response.status_code == 302
    assert response.headers["Location"] == detail_url(row)
    issued = reload(tenant, row)
    assert issued.status == Invoice.Status.ISSUED
    assert issued.reference.startswith("INV-")
    assert f"issued as {issued.reference}" in text(client.get(response.headers["Location"]))
    enqueued.assert_called_once()


def test_a_credit_note_draft_is_issued_here_too(client: Client) -> None:
    """The editor does not open credit notes, so the issue action covers them.

    Args:
        client: Django test client fixture.
    """
    tenant, user = signed_in(client)
    original = issue(tenant, user.pk, make_customer(tenant))
    with tenant_context(tenant.pk):
        note = draft_credit_note(owner_principal(tenant, user.pk), original)
    assert client.post(f"/invoices/{note.pk}/issue/").status_code == 302
    issued = reload(tenant, note)
    assert issued.status == Invoice.Status.ISSUED
    assert issued.reference.startswith("CN-")


def test_issuing_with_htmx_redirects_through_a_header(client: Client) -> None:
    """HTMX gets HX-Redirect instead of a 302.

    Args:
        client: Django test client fixture.
    """
    tenant, user = signed_in(client)
    row = draft(tenant, user.pk, make_customer(tenant))
    response = client.post(f"/invoices/{row.pk}/issue/", headers=HTMX)
    assert response.status_code == 200
    assert response.headers["HX-Redirect"] == detail_url(row)
    assert reload(tenant, row).status == Invoice.Status.ISSUED


def test_issuing_needs_post(client: Client) -> None:
    """A GET is a 405 and changes nothing.

    Args:
        client: Django test client fixture.
    """
    tenant, user = signed_in(client)
    row = draft(tenant, user.pk, make_customer(tenant))
    assert client.get(f"/invoices/{row.pk}/issue/").status_code == 405
    assert reload(tenant, row).status == Invoice.Status.DRAFT


def test_issuing_twice_is_a_message_not_an_error(client: Client) -> None:
    """The service refuses a second issue and the page says so.

    Args:
        client: Django test client fixture.
    """
    tenant, user = signed_in(client)
    row = issue(tenant, user.pk, make_customer(tenant))
    response = client.post(f"/invoices/{row.pk}/issue/")
    assert response.status_code == 302
    assert "could not be issued" in page(client, row)
    assert reload(tenant, row).reference == row.reference


def test_a_draft_without_lines_is_refused_with_the_reason(client: Client) -> None:
    """A validation error of the service becomes a message with its text.

    Args:
        client: Django test client fixture.
    """
    tenant, user = signed_in(client)
    row = draft(tenant, user.pk, make_customer(tenant))
    with tenant_context(tenant.pk):
        row.lines.all().delete()
    assert client.post(f"/invoices/{row.pk}/issue/").status_code == 302
    assert "needs at least one line" in page(client, row)
    assert reload(tenant, row).status == Invoice.Status.DRAFT


def test_an_invoice_that_vanishes_before_the_service_runs_is_a_404(
    client: Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A draft deleted between the lookup and the service is a 404, not a 500.

    Args:
        client: Django test client fixture.
        monkeypatch: Pytest monkeypatch fixture.
    """
    tenant, user = signed_in(client)
    row = draft(tenant, user.pk, make_customer(tenant))

    def vanished(*args: object) -> None:
        raise Invoice.DoesNotExist

    monkeypatch.setattr("web.actions.issue_invoice", vanished)
    assert client.post(f"/invoices/{row.pk}/issue/").status_code == 404


def test_the_send_form_has_a_fresh_key_per_render_and_the_customer_emails(
    client: Client,
) -> None:
    """Each render of the page carries a new hidden key; recipients default to the customer.

    Args:
        client: Django test client fixture.
    """
    tenant, user = signed_in(client)
    customer = make_customer(tenant)
    with tenant_context(tenant.pk):
        customer.emails = ["bill@globex.test", "ap@globex.test"]
        customer.save()
    row = issue(tenant, user.pk, customer)
    first, second = page(client, row), page(client, row)
    assert f'action="/invoices/{row.pk}/send/"' in first
    assert "bill@globex.test, ap@globex.test" in first

    def key(body: str) -> str:
        return body.split('name="key" value="')[1].split('"')[0]

    assert key(first) != key(second)
    assert len(key(first)) == 36


def test_only_an_issued_invoice_shows_the_send_form(client: Client) -> None:
    """The form is offered on an issued invoice and never on a draft.

    Args:
        client: Django test client fixture.
    """
    tenant, user = signed_in(client)
    row = draft(tenant, user.pk, make_customer(tenant))
    assert "/send/" not in page(client, row)
    issued = issue(tenant, user.pk, make_customer(tenant, "Initech"))
    assert "/send/" in page(client, issued)


def post_send(
    client: Client,
    invoice: Invoice,
    key: str = "k-1",
    recipients: str = "bill@globex.test",
    **headers: str,
) -> object:
    """Post the send form.

    Args:
        client: Test client to post with.
        invoice: Invoice to send.
        key: Idempotency key of the form.
        recipients: Recipients as typed.
        **headers: Extra request headers.

    Returns:
        The response.
    """
    return client.post(
        f"/invoices/{invoice.pk}/send/",
        {"key": key, "recipients": recipients},
        headers=headers or None,
    )


def test_sending_stores_the_request_and_queues_the_email(
    client: Client, enqueued_email: MagicMock
) -> None:
    """The recipients are split on commas, spaces and semicolons and stored once each.

    Args:
        client: Django test client fixture.
        enqueued_email: Mock standing in for the email task delay.
    """
    tenant, user = signed_in(client)
    row = issue(tenant, user.pk, make_customer(tenant))
    response = post_send(client, row, recipients="a@x.test, b@x.test;a@x.test c@x.test")
    assert response.status_code == 302  # type: ignore[attr-defined]
    [email] = sends(tenant)
    assert email.recipients == ["a@x.test", "b@x.test", "c@x.test"]
    assert email.idempotency_key == "k-1"
    enqueued_email.assert_called_once()
    assert "queued" in page(client, row)


def test_trailing_separators_in_the_recipients_are_ignored(
    client: Client, enqueued_email: MagicMock
) -> None:
    """A comma or semicolon at either end of the typed list is not an empty address.

    Args:
        client: Django test client fixture.
        enqueued_email: Mock standing in for the email task delay.
    """
    tenant, user = signed_in(client)
    row = issue(tenant, user.pk, make_customer(tenant))
    response = post_send(client, row, recipients=", a@x.test; b@x.test,")
    assert response.status_code == 302  # type: ignore[attr-defined]
    [email] = sends(tenant)
    assert email.recipients == ["a@x.test", "b@x.test"]


def test_recipients_made_only_of_separators_send_nothing(
    client: Client, enqueued_email: MagicMock
) -> None:
    """Commas and spaces alone are no address: nothing is stored and the member is told why.

    Args:
        client: Django test client fixture.
        enqueued_email: Mock standing in for the email task delay.
    """
    tenant, user = signed_in(client)
    row = issue(tenant, user.pk, make_customer(tenant))
    post_send(client, row, recipients=" , ; ")
    assert sends(tenant) == []
    enqueued_email.assert_not_called()
    assert "Enter at least one email address." in page(client, row)


def test_a_double_submit_sends_once(client: Client, enqueued_email: MagicMock) -> None:
    """The same key and recipients twice store one request; other recipients under it are refused.

    Args:
        client: Django test client fixture.
        enqueued_email: Mock standing in for the email task delay.
    """
    tenant, user = signed_in(client)
    row = issue(tenant, user.pk, make_customer(tenant))
    post_send(client, row, key="same", recipients="first@x.test")
    post_send(client, row, key="same", recipients="first@x.test")
    [email] = sends(tenant)
    assert email.recipients == ["first@x.test"]
    enqueued_email.assert_called_once()
    post_send(client, row, key="same", recipients="second@x.test")
    assert len(sends(tenant)) == 1
    enqueued_email.assert_called_once()
    assert "This idempotency key was used with other recipients." in page(client, row)
    post_send(client, row, key="other", recipients="second@x.test")
    assert len(sends(tenant)) == 2


def test_sending_with_htmx_redirects_through_a_header(client: Client) -> None:
    """HTMX gets HX-Redirect to the detail page.

    Args:
        client: Django test client fixture.
    """
    tenant, user = signed_in(client)
    row = issue(tenant, user.pk, make_customer(tenant))
    response = post_send(client, row, **HTMX)
    assert response.headers["HX-Redirect"] == detail_url(row)  # type: ignore[attr-defined]
    assert len(sends(tenant)) == 1


@pytest.mark.parametrize(
    ("key", "recipients", "reason"),
    [
        ("k", "not-an-address", "valid email"),
        ("k", "  ", "required"),
        ("", "a@x.test", "required"),
        ("k" * 101, "a@x.test", "at most 100"),
    ],
)
def test_a_bad_form_is_a_message_and_stores_nothing(
    client: Client, key: str, recipients: str, reason: str
) -> None:
    """Invalid input is explained on the detail page and nothing is requested.

    Args:
        client: Django test client fixture.
        key: Posted key.
        recipients: Posted recipients.
        reason: Text the message must contain.
    """
    tenant, user = signed_in(client)
    row = issue(tenant, user.pk, make_customer(tenant))
    response = post_send(client, row, key=key, recipients=recipients)
    assert response.status_code == 302  # type: ignore[attr-defined]
    assert reason in page(client, row)
    assert sends(tenant) == []


def test_a_draft_cannot_be_sent(client: Client) -> None:
    """A forged post for a draft is refused by the service with a message.

    Args:
        client: Django test client fixture.
    """
    tenant, user = signed_in(client)
    row = draft(tenant, user.pk, make_customer(tenant))
    post_send(client, row)
    assert "could not be sent" in page(client, row)
    assert sends(tenant) == []


def test_a_key_used_for_another_invoice_is_a_message(client: Client) -> None:
    """The service refuses a key that belongs to another invoice.

    Args:
        client: Django test client fixture.
    """
    tenant, user = signed_in(client)
    first = issue(tenant, user.pk, make_customer(tenant))
    second = issue(tenant, user.pk, make_customer(tenant, "Initech"))
    post_send(client, first, key="shared")
    post_send(client, second, key="shared")
    assert "used for another invoice" in page(client, second)
    assert len(sends(tenant)) == 1


def test_sending_an_invoice_that_vanished_is_a_404(
    client: Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A service that no longer finds the invoice is a 404.

    Args:
        client: Django test client fixture.
        monkeypatch: Pytest monkeypatch fixture.
    """
    tenant, user = signed_in(client)
    row = issue(tenant, user.pk, make_customer(tenant))

    def vanished(*args: object) -> None:
        raise Invoice.DoesNotExist

    monkeypatch.setattr("web.actions.send_invoice", vanished)
    assert post_send(client, row).status_code == 404  # type: ignore[attr-defined]


def test_the_detail_lists_the_sends_in_the_tenant_timezone(client: Client) -> None:
    """Each send shows recipients, a status and its time in the zone of the company.

    Args:
        client: Django test client fixture.
    """
    tenant, user = signed_in(client)
    tenant.timezone = "Pacific/Honolulu"
    tenant.save()
    row = issue(tenant, user.pk, make_customer(tenant))
    with tenant_context(tenant.pk):
        writer = owner_principal(tenant, user.pk)
        done = send_invoice(writer, row, "done", ["paid@x.test"])
        send_invoice(writer, row, "waiting", ["later@x.test"])
        InvoiceEmail.objects.filter(pk=done.pk).update(
            sent_at=datetime(2026, 6, 15, 3, 30, tzinfo=UTC)
        )
    body = page(client, row)
    assert "paid@x.test" in body
    assert "later@x.test" in body
    assert "Sent" in body
    assert "Queued" in body
    assert "Jun 14, 2026 17:30 HST" in body


def test_a_detail_without_sends_says_so(client: Client) -> None:
    """An issued invoice that was never sent shows an empty state.

    Args:
        client: Django test client fixture.
    """
    tenant, user = signed_in(client)
    row = issue(tenant, user.pk, make_customer(tenant))
    assert "Not sent yet" in page(client, row)


def test_a_viewer_sees_the_sends_but_no_action_and_gets_403_on_each(client: Client) -> None:
    """A read-only member reads the page without buttons and cannot post to any action.

    Args:
        client: Django test client fixture.
    """
    tenant = viewer_signed_in(client)
    tenant.legal_name = "Viewer Co"
    tenant.address_line1, tenant.city = "1 Main St", "Austin"
    tenant.state, tenant.postal_code = "TX", "78701"
    tenant.save()
    with tenant_context(tenant.pk):
        customer = Customer.objects.create(name="Globex")
    owner = Membership.objects.get(tenant=tenant).user
    row = issue(tenant, owner.pk, customer)
    own_draft = draft(tenant, owner.pk, customer)
    with tenant_context(tenant.pk):
        send_invoice(owner_principal(tenant, owner.pk), row, "seen", ["seen@x.test"])
    body = page(client, row)
    assert "seen@x.test" in body
    assert "/send/" not in body
    assert "/issue/" not in page(client, own_draft)
    assert client.post(f"/invoices/{own_draft.pk}/issue/").status_code == 403
    assert post_send(client, row).status_code == 403  # type: ignore[attr-defined]
    assert reload(tenant, own_draft).status == Invoice.Status.DRAFT
    assert len(sends(tenant)) == 1


def credit_url(invoice: Invoice) -> str:
    """Build the credit note endpoint of an invoice.

    Args:
        invoice: Invoice to credit.

    Returns:
        The URL path.
    """
    return f"/invoices/{invoice.pk}/credit-note/"


def pay_url(invoice: Invoice) -> str:
    """Build the payment endpoint of an invoice.

    Args:
        invoice: Invoice to pay.

    Returns:
        The URL path.
    """
    return f"/invoices/{invoice.pk}/payment/"


def post_payment(
    client: Client,
    invoice: Invoice,
    amount: str = "5.25",
    value_date: str = "2026-06-15",
    reference: str = "WIRE-1",
    **headers: str,
) -> Any:
    """Post the payment form.

    Args:
        client: Test client to post with.
        invoice: Invoice that is paid.
        amount: Amount as typed.
        value_date: Value date as typed.
        reference: Reference as typed.
        **headers: Extra request headers.

    Returns:
        The response.
    """
    data = {"amount": amount, "value_date": value_date, "reference": reference}
    return client.post(pay_url(invoice), data, headers=headers or None)


def payments(tenant: Tenant) -> list[Payment]:
    """List the payments of a tenant.

    Args:
        tenant: Tenant to read.

    Returns:
        The payments, oldest first.
    """
    with tenant_context(tenant.pk):
        return list(Payment.objects.order_by("created_at"))


def test_the_credit_note_and_payment_urls_sit_under_the_invoice() -> None:
    """The endpoints have stable names and paths."""
    assert reverse("web:invoice_credit_note", args=[UID]) == f"/invoices/{UID}/credit-note/"
    assert reverse("web:invoice_payment", args=[UID]) == f"/invoices/{UID}/payment/"


def test_only_an_issued_invoice_offers_a_credit_note(client: Client) -> None:
    """The button shows on an issued invoice, not on a draft or on a credit note.

    Args:
        client: Django test client fixture.
    """
    tenant, user = signed_in(client)
    row = issue(tenant, user.pk, make_customer(tenant))
    with tenant_context(tenant.pk):
        note = draft_credit_note(owner_principal(tenant, user.pk), row)
    own_draft = draft(tenant, user.pk, make_customer(tenant, "Initech"))
    assert f'action="{credit_url(row)}"' in page(client, row)
    assert "/credit-note/" not in page(client, own_draft)
    assert "/credit-note/" not in page(client, note)


def test_a_credit_note_is_drafted_for_the_full_amount(client: Client) -> None:
    """The POST drafts the credit note and opens it, ready to be issued.

    Args:
        client: Django test client fixture.
    """
    tenant, user = signed_in(client)
    row = issue(tenant, user.pk, make_customer(tenant), cents=4321)
    response = client.post(credit_url(row))
    with tenant_context(tenant.pk):
        note = Invoice.objects.get(kind=Invoice.Kind.CREDIT_NOTE)
    assert note.original_id == row.pk
    assert (note.status, note.total) == (Invoice.Status.DRAFT, 4321)
    assert response.status_code == 302
    assert response.headers["Location"] == detail_url(note)
    body = text(client.get(response.headers["Location"]))
    assert "credit note was drafted" in body
    assert f'action="/invoices/{note.pk}/issue/"' in body


def test_drafting_a_credit_note_with_htmx_redirects_to_it(client: Client) -> None:
    """HTMX gets HX-Redirect to the credit note.

    Args:
        client: Django test client fixture.
    """
    tenant, user = signed_in(client)
    row = issue(tenant, user.pk, make_customer(tenant))
    response = client.post(credit_url(row), headers=HTMX)
    with tenant_context(tenant.pk):
        note = Invoice.objects.get(kind=Invoice.Kind.CREDIT_NOTE)
    assert response.headers["HX-Redirect"] == detail_url(note)


def test_a_draft_cannot_be_credited(client: Client) -> None:
    """A forged post for a draft is refused with a message, and no note is created.

    Args:
        client: Django test client fixture.
    """
    tenant, user = signed_in(client)
    row = draft(tenant, user.pk, make_customer(tenant))
    response = client.post(credit_url(row))
    assert response.headers["Location"] == detail_url(row)
    assert "could not be credited" in page(client, row)
    with tenant_context(tenant.pk):
        assert not Invoice.objects.filter(kind=Invoice.Kind.CREDIT_NOTE).exists()


def test_a_credit_note_needs_post(client: Client) -> None:
    """A GET is a 405.

    Args:
        client: Django test client fixture.
    """
    tenant, user = signed_in(client)
    row = issue(tenant, user.pk, make_customer(tenant))
    assert client.get(credit_url(row)).status_code == 405


def test_crediting_an_invoice_that_vanished_is_a_404(
    client: Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A service that no longer finds the invoice is a 404.

    Args:
        client: Django test client fixture.
        monkeypatch: Pytest monkeypatch fixture.
    """
    tenant, user = signed_in(client)
    row = issue(tenant, user.pk, make_customer(tenant))

    def vanished(*args: object) -> None:
        raise Invoice.DoesNotExist

    monkeypatch.setattr("web.actions.draft_credit_note", vanished)
    assert client.post(credit_url(row)).status_code == 404


def test_the_payment_form_defaults_to_the_balance_and_the_tenant_date(client: Client) -> None:
    """The amount is the balance due and the date is today in the zone of the company.

    Args:
        client: Django test client fixture.
    """
    tenant, user = signed_in(client)
    tenant.timezone = "Pacific/Kiritimati"
    tenant.save()
    row = issue(tenant, user.pk, make_customer(tenant), cents=123456)
    body = page(client, row)
    today = timezone.localdate(timezone=ZoneInfo("Pacific/Kiritimati")).isoformat()
    assert f'action="{pay_url(row)}"' in body
    assert 'value="1234.56"' in body
    assert f'value="{today}"' in body


def test_a_partial_payment_is_stored_and_allocated(client: Client) -> None:
    """The amount is parsed with Decimal into cents and the invoice becomes partially paid.

    Args:
        client: Django test client fixture.
    """
    tenant, user = signed_in(client)
    row = issue(tenant, user.pk, make_customer(tenant), cents=1000)
    response = post_payment(client, row, amount="0.10")
    assert response.status_code == 302
    assert response.headers["Location"] == detail_url(row)
    [payment] = payments(tenant)
    assert (payment.amount, payment.currency) == (10, "USD")
    assert payment.value_date == date(2026, 6, 15)
    assert payment.reference == "WIRE-1"
    assert payment.source == Payment.Source.MANUAL
    assert reload(tenant, row).status == Invoice.Status.PARTIALLY_PAID
    body = page(client, row)
    assert "payment was recorded" in body
    assert "WIRE-1" in body
    assert "9.90 USD" in body


def test_paying_the_balance_marks_the_invoice_paid(client: Client) -> None:
    """A payment of the whole balance settles the invoice and hides the form.

    Args:
        client: Django test client fixture.
    """
    tenant, user = signed_in(client)
    row = issue(tenant, user.pk, make_customer(tenant), cents=1000)
    post_payment(client, row, amount="10.00", reference="")
    assert reload(tenant, row).status == Invoice.Status.PAID
    assert "/payment/" not in page(client, row)


def test_paying_with_htmx_redirects_through_a_header(client: Client) -> None:
    """HTMX gets HX-Redirect to the detail page.

    Args:
        client: Django test client fixture.
    """
    tenant, user = signed_in(client)
    row = issue(tenant, user.pk, make_customer(tenant))
    response = post_payment(client, row, **HTMX)
    assert response.headers["HX-Redirect"] == detail_url(row)
    assert len(payments(tenant)) == 1


@pytest.mark.parametrize(
    ("amount", "value_date", "reason"),
    [
        ("10.01", "2026-06-15", "At most the balance due of 10.00 USD"),
        ("0", "2026-06-15", "greater than or equal to 0.01"),
        ("-1", "2026-06-15", "greater than or equal to 0.01"),
        ("", "2026-06-15", "This field is required"),
        ("abc", "2026-06-15", "Enter a number"),
        ("1.005", "2026-06-15", "no more than 2 decimal places"),
        ("5", "", "This field is required"),
        ("5", "15/06/2026", "Enter a valid date"),
    ],
)
@pytest.mark.parametrize("htmx", [False, True])
def test_a_bad_payment_is_refused_inline_with_422(
    client: Client, amount: str, value_date: str, reason: str, htmx: bool
) -> None:
    """The form is shown again with the error and what was typed; nothing is stored.

    Args:
        client: Django test client fixture.
        amount: Posted amount.
        value_date: Posted date.
        reason: Text the page must contain.
        htmx: Whether the request comes from HTMX.
    """
    tenant, user = signed_in(client)
    row = issue(tenant, user.pk, make_customer(tenant), cents=1000)
    headers = HTMX if htmx else {}
    response = post_payment(client, row, amount, value_date, reference="KEEP-ME", **headers)
    assert response.status_code == 422
    body = text(response)
    assert reason in body
    assert 'value="KEEP-ME"' in body
    assert "<html" in body
    assert payments(tenant) == []
    assert reload(tenant, row).status == Invoice.Status.ISSUED


def test_a_service_refusal_is_shown_on_the_form(
    client: Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A validation error of the service, such as a balance that shrank, is a 422 on the form.

    Args:
        client: Django test client fixture.
        monkeypatch: Pytest monkeypatch fixture.
    """
    tenant, user = signed_in(client)
    row = issue(tenant, user.pk, make_customer(tenant))

    def refuse(*args: object) -> None:
        raise ValidationError("The balance changed.")

    monkeypatch.setattr("web.actions.record_payment", refuse)
    response = post_payment(client, row)
    assert response.status_code == 422
    assert "The balance changed." in text(response)


def test_a_draft_cannot_be_paid(client: Client) -> None:
    """A forged post for a draft is refused by the service with a message.

    Args:
        client: Django test client fixture.
    """
    tenant, user = signed_in(client)
    row = draft(tenant, user.pk, make_customer(tenant))
    response = post_payment(client, row, amount="1.00")
    assert response.status_code == 302
    assert "could not be paid" in page(client, row)
    assert payments(tenant) == []


def test_paying_an_invoice_that_vanished_is_a_404(
    client: Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A service that no longer finds the invoice is a 404.

    Args:
        client: Django test client fixture.
        monkeypatch: Pytest monkeypatch fixture.
    """
    tenant, user = signed_in(client)
    row = issue(tenant, user.pk, make_customer(tenant))

    def vanished(*args: object) -> None:
        raise Invoice.DoesNotExist

    monkeypatch.setattr("web.actions.record_payment", vanished)
    assert post_payment(client, row).status_code == 404


def test_a_payment_needs_post(client: Client) -> None:
    """A GET is a 405.

    Args:
        client: Django test client fixture.
    """
    tenant, user = signed_in(client)
    row = issue(tenant, user.pk, make_customer(tenant))
    assert client.get(pay_url(row)).status_code == 405


def test_a_viewer_sees_neither_button_nor_form_and_gets_403(client: Client) -> None:
    """A read-only member cannot credit or pay.

    Args:
        client: Django test client fixture.
    """
    tenant = viewer_signed_in(client)
    tenant.legal_name = "Viewer Co"
    tenant.address_line1, tenant.city = "1 Main St", "Austin"
    tenant.state, tenant.postal_code = "TX", "78701"
    tenant.save()
    with tenant_context(tenant.pk):
        customer = Customer.objects.create(name="Globex")
    owner = Membership.objects.get(tenant=tenant).user
    row = issue(tenant, owner.pk, customer)
    body = page(client, row)
    assert "/credit-note/" not in body
    assert "/payment/" not in body
    assert client.post(credit_url(row)).status_code == 403
    assert post_payment(client, row).status_code == 403
    assert payments(tenant) == []


def sends_tag(body: str) -> str:
    """Cut the opening tag of the email list out of a page or fragment.

    Args:
        body: Page or fragment as text.

    Returns:
        The tag that carries the id invoice-sends.
    """
    start = body.index('id="invoice-sends"')
    return body[body.rindex("<", 0, start) : body.index(">", start)]


def test_a_queued_email_polls_the_list_and_the_status(client: Client) -> None:
    """While an email waits for delivery the list asks for itself and the status.

    Args:
        client: Django test client fixture.
    """
    tenant, user = signed_in(client)
    row = issue(tenant, user.pk, make_customer(tenant))
    with tenant_context(tenant.pk):
        send_invoice(owner_principal(tenant, user.pk), row, "waiting", ["later@x.test"])
    body = page(client, row)
    tag = sends_tag(body)
    assert f'hx-get="/invoices/{row.pk}/"' in tag
    assert 'hx-trigger="every 2s"' in tag
    assert 'hx-select="#invoice-sends"' in tag
    assert 'hx-select-oob="#invoice-status"' in tag
    assert 'hx-target="this"' in tag
    assert 'hx-swap="outerHTML"' in tag
    assert 'aria-live="polite"' in tag
    assert 'id="invoice-status"' in body


def test_the_email_list_stops_polling_when_every_email_is_sent_or_none_exist(
    client: Client,
) -> None:
    """Delivered emails, or none at all, leave nothing to wait for.

    Args:
        client: Django test client fixture.
    """
    tenant, user = signed_in(client)
    row = issue(tenant, user.pk, make_customer(tenant))
    assert "hx-trigger" not in sends_tag(page(client, row))
    with tenant_context(tenant.pk):
        done = send_invoice(owner_principal(tenant, user.pk), row, "done", ["paid@x.test"])
        InvoiceEmail.objects.filter(pk=done.pk).update(sent_at=timezone.now())
    assert "hx-trigger" not in sends_tag(page(client, row))


def test_the_send_form_stays_outside_the_polled_list(client: Client) -> None:
    """A swap of the list never replaces the recipients field being typed in.

    Args:
        client: Django test client fixture.
    """
    tenant, user = signed_in(client)
    row = issue(tenant, user.pk, make_customer(tenant))
    with tenant_context(tenant.pk):
        send_invoice(owner_principal(tenant, user.pk), row, "waiting", ["later@x.test"])
    body = page(client, row)
    start = body.index('id="invoice-sends"')
    wrapper = body[start : body.index("</div>", start)]
    assert "later@x.test" in wrapper
    assert 'id="id_recipients"' not in wrapper
    assert 'id="id_recipients"' in body
