"""Payment reminders in the tenant UI: drafting with the assistant, review, edit and send."""

import json
from collections.abc import Callable
from datetime import timedelta
from decimal import Decimal
from typing import Any
from unittest.mock import MagicMock

import pytest
from django.core.exceptions import ValidationError
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from assistant.llm import BudgetExceeded, LLMError, OpenRouterClient
from assistant.tools import ToolError
from billing.models import AuditEvent, Invoice, InvoiceEmail, Reminder
from tenancy.context import tenant_context
from tenancy.models import Membership, Tenant
from tests.test_assistant_llm import FakeTransport, usage_reply
from tests.test_tenancy_services import make_user
from tests.test_tenant_selection import text
from tests.test_web_customers import make_customer
from tests.test_web_dashboard import signed_in
from tests.test_web_invoices import HTMX, issue
from web.ai import REMINDER_BUDGET_SPENT, REMINDER_FAILED, REMINDER_NOT_SET_UP

pytestmark = pytest.mark.django_db(transaction=True)

EMAILS = ["ap@bolt.example", "boss@bolt.example"]
NOT_OVERDUE = "Only an overdue invoice can get a reminder."


def model_reply(subject: str = "Invoice overdue", body: str = "Please pay now.") -> dict[str, Any]:
    """Build the answer of the model for a firm reminder.

    Args:
        subject: Subject line the model writes.
        body: Body the model writes.

    Returns:
        The response a transport gives back.
    """
    draft = {"tone": "firm", "subject": subject, "body": body}
    return usage_reply(json.dumps(draft), cost=Decimal("0.000123"))


@pytest.fixture
def model(monkeypatch: pytest.MonkeyPatch, settings: Any) -> FakeTransport:
    """Configure a fake key and put a transport without answers behind the client.

    Args:
        monkeypatch: Pytest monkeypatch fixture.
        settings: Pytest-django settings fixture.

    Returns:
        The transport; tests queue answers in its responses.
    """
    settings.OPENROUTER_API_KEY = "test-key-not-real"
    transport = FakeTransport()
    monkeypatch.setattr(
        "web.ai.OpenRouterClient", lambda principal: OpenRouterClient(principal, transport)
    )
    return transport


@pytest.fixture
def later(monkeypatch: pytest.MonkeyPatch) -> Callable[[], None]:
    """Build a function that moves the service clock ten days ahead once invoices are issued.

    Args:
        monkeypatch: Pytest monkeypatch fixture.

    Returns:
        The function that moves the clock, from the real time however often it is called.
    """
    real_now = timezone.now

    def move() -> None:
        ahead = real_now() + timedelta(days=10)
        monkeypatch.setattr("billing.services.timezone.now", lambda: ahead)

    return move


def make_invoice(
    tenant: Tenant, user_id: int, later: Callable[[], None], overdue: bool = True
) -> Invoice:
    """Issue an invoice of a customer with two emails, then move the service clock ahead.

    Issuing moves a past due date to the next payment term, so the invoice falls due in three
    days and the clock moves ten days ahead: it is then seven days overdue. An invoice that is
    not overdue falls due in thirty days.

    Args:
        tenant: Tenant that owns the invoice.
        user_id: Primary key of the acting user.
        later: Moves the clock ahead.
        overdue: Whether the invoice is past its due date once the clock moved.

    Returns:
        The issued invoice.
    """
    customer = make_customer(tenant, "Bolt")
    with tenant_context(tenant.pk):
        customer.emails = EMAILS
        customer.save()
    due = timezone.localdate() + timedelta(days=3 if overdue else 30)
    invoice = issue(tenant, user_id, customer, 125000, due=due)
    later()
    return invoice


def new_url(invoice: Invoice) -> str:
    """Build the URL of the page that drafts a reminder.

    Args:
        invoice: Invoice to chase.

    Returns:
        The URL path.
    """
    return f"/ai/reminders/new/{invoice.pk}/"


def stored(tenant: Tenant) -> list[Reminder]:
    """List the reminders of a tenant, oldest first.

    Args:
        tenant: Tenant to read.

    Returns:
        The reminders.
    """
    with tenant_context(tenant.pk):
        return list(Reminder.objects.select_related("email").order_by("created_at"))


def add_reminder(tenant: Tenant, invoice: Invoice, subject: str = "Gentle nudge") -> Reminder:
    """Store a draft reminder directly.

    Args:
        tenant: Tenant that owns the invoice.
        invoice: Invoice to chase.
        subject: Subject line.

    Returns:
        The draft.
    """
    with tenant_context(tenant.pk):
        reminder: Reminder = Reminder.objects.create(
            invoice=invoice, tone=Reminder.Tone.FRIENDLY, subject=subject, body="Please pay."
        )
    return reminder


def review_url(reminder: Reminder) -> str:
    """Build the URL of the review page of a reminder.

    Args:
        reminder: Reminder to open.

    Returns:
        The URL path.
    """
    return f"/ai/reminders/{reminder.pk}/"


def send_form(subject: str = "Second notice", body: str = "Pay by Friday.") -> dict[str, str]:
    """Build the data of the review form.

    Args:
        subject: Subject typed.
        body: Body typed.

    Returns:
        The form data.
    """
    return {"subject": subject, "body": body, "recipients": "ap@bolt.example; cfo@bolt.example"}


def viewer_of(tenant: Tenant) -> Client:
    """Sign in a read-only member of an existing tenant.

    Args:
        tenant: Tenant to join as a viewer.

    Returns:
        The signed-in client.
    """
    user = make_user("vic")
    Membership.objects.create(user=user, tenant=tenant, role=Membership.Role.VIEWER)
    viewer = Client()
    viewer.force_login(user)
    viewer.post(f"/tenants/{tenant.pk}/select/")
    return viewer


def test_the_routes_are_named() -> None:
    """Both pages have stable names and paths."""
    invoice_pk = "6f1d1a2e-0000-4000-8000-000000000001"
    assert reverse("web:ai_reminder_new", args=[invoice_pk]) == f"/ai/reminders/new/{invoice_pk}/"
    assert reverse("web:ai_reminder", args=[invoice_pk]) == f"/ai/reminders/{invoice_pk}/"


def test_the_draft_page_shows_the_invoice_and_a_button(
    client: Client, model: FakeTransport, later: Callable[[], None]
) -> None:
    """A GET names the invoice, says nothing is sent yet and offers one POST button.

    Args:
        client: Django test client fixture.
        model: Transport behind the model client.
        later: Moves the clock ahead.
    """
    tenant, user = signed_in(client)
    invoice = make_invoice(tenant, user.pk, later)
    body = text(client.get(new_url(invoice)))
    assert "Draft a reminder with AI" in body
    assert invoice.reference in body
    assert "Bolt" in body
    assert "1,250.00 USD" in body
    assert "nothing is sent until you click Send" in body
    assert "Draft reminder" in body
    assert 'method="post"' in body
    assert model.calls == []


def test_a_post_drafts_stores_and_redirects_to_the_review(
    client: Client, model: FakeTransport, later: Callable[[], None]
) -> None:
    """The model is called once, the reminder is stored as a draft by the assistant.

    Args:
        client: Django test client fixture.
        model: Transport behind the model client.
        later: Moves the clock ahead.
    """
    tenant, user = signed_in(client)
    invoice = make_invoice(tenant, user.pk, later)
    model.responses.append(model_reply())
    response = client.post(new_url(invoice))
    [reminder] = stored(tenant)
    assert response.status_code == 302
    assert response.headers["Location"] == review_url(reminder)
    assert (reminder.invoice_id, reminder.tone) == (invoice.pk, "firm")
    assert reminder.email is None
    assert len(model.calls) == 1
    with tenant_context(tenant.pk):
        event = AuditEvent.objects.get(action="reminder.drafted")
    assert (event.actor_kind, event.actor_user_id) == (AuditEvent.ActorKind.AI, user.pk)


def test_a_htmx_post_redirects_with_the_htmx_header(
    client: Client, model: FakeTransport, later: Callable[[], None]
) -> None:
    """HTMX is told to navigate rather than to follow a 302 inside the swap.

    Args:
        client: Django test client fixture.
        model: Transport behind the model client.
        later: Moves the clock ahead.
    """
    tenant, user = signed_in(client)
    invoice = make_invoice(tenant, user.pk, later)
    model.responses.append(model_reply())
    response = client.post(new_url(invoice), headers=HTMX)
    [reminder] = stored(tenant)
    assert response.headers["HX-Redirect"] == review_url(reminder)


def test_without_a_key_the_page_says_so_and_never_calls_the_model(
    client: Client, model: FakeTransport, settings: Any, later: Callable[[], None]
) -> None:
    """With no key there is no button, and a post stores nothing.

    Args:
        client: Django test client fixture.
        model: Transport behind the model client.
        settings: Pytest-django settings fixture.
        later: Moves the clock ahead.
    """
    tenant, user = signed_in(client)
    invoice = make_invoice(tenant, user.pk, later)
    settings.OPENROUTER_API_KEY = ""
    for response in (client.get(new_url(invoice)), client.post(new_url(invoice))):
        body = text(response)
        assert response.status_code == 200
        assert text_of(REMINDER_NOT_SET_UP) in body
        assert "Draft reminder" not in body
    assert model.calls == []
    assert stored(tenant) == []


def text_of(message: str) -> str:
    """Escape a message the way the template does, for a comparison with a page.

    Args:
        message: Plain message.

    Returns:
        The message with the apostrophe escaped.
    """
    return message.replace("'", "&#x27;")


def test_a_spent_budget_replaces_the_button_and_never_calls_the_model(
    client: Client, model: FakeTransport, settings: Any, later: Callable[[], None]
) -> None:
    """Both the page and the post say the budget is spent.

    Args:
        client: Django test client fixture.
        model: Transport behind the model client.
        settings: Pytest-django settings fixture.
        later: Moves the clock ahead.
    """
    tenant, user = signed_in(client)
    invoice = make_invoice(tenant, user.pk, later)
    settings.LLM_TENANT_MONTHLY_BUDGET_MICROS = 0
    for response in (client.get(new_url(invoice)), client.post(new_url(invoice))):
        body = text(response)
        assert response.status_code == 200
        assert text_of(REMINDER_BUDGET_SPENT) in body
        assert "Draft reminder" not in body
    assert model.calls == []
    assert stored(tenant) == []


def test_a_budget_spent_during_the_call_shows_the_notice(
    client: Client, model: FakeTransport, monkeypatch: pytest.MonkeyPatch, later: Callable[[], None]
) -> None:
    """A BudgetExceeded raised by the client is the same notice.

    Args:
        client: Django test client fixture.
        model: Transport behind the model client.
        monkeypatch: Pytest monkeypatch fixture.
        later: Moves the clock ahead.
    """
    tenant, user = signed_in(client)
    invoice = make_invoice(tenant, user.pk, later)

    def spent(*args: Any) -> None:
        raise BudgetExceeded("spent")

    monkeypatch.setattr("web.ai.draft_reminder", spent)
    response = client.post(new_url(invoice))
    assert response.status_code == 200
    assert text_of(REMINDER_BUDGET_SPENT) in text(response)


def test_a_refusal_of_the_tool_during_the_call_shows_its_message(
    client: Client, model: FakeTransport, monkeypatch: pytest.MonkeyPatch, later: Callable[[], None]
) -> None:
    """An invoice paid between the page and the post makes the tool refuse with a 422.

    Args:
        client: Django test client fixture.
        model: Transport behind the model client.
        monkeypatch: Pytest monkeypatch fixture.
        later: Moves the clock ahead.
    """
    tenant, user = signed_in(client)
    invoice = make_invoice(tenant, user.pk, later)

    def refused(*args: Any) -> None:
        raise ToolError("The invoice was paid meanwhile.")

    monkeypatch.setattr("web.ai.draft_reminder", refused)
    response = client.post(new_url(invoice))
    body = text(response)
    assert response.status_code == 422
    assert 'role="alert"' in body
    assert "The invoice was paid meanwhile." in body
    assert stored(tenant) == []


def test_an_invoice_that_is_not_overdue_gets_a_notice_and_no_draft(
    client: Client, model: FakeTransport, later: Callable[[], None]
) -> None:
    """The page says why and has no button; a post stores nothing and calls no model.

    Args:
        client: Django test client fixture.
        model: Transport behind the model client.
        later: Moves the clock ahead.
    """
    tenant, user = signed_in(client)
    invoice = make_invoice(tenant, user.pk, later, overdue=False)
    page = text(client.get(new_url(invoice)))
    assert "Only an overdue invoice can get a reminder." in page
    assert "Draft reminder" not in page
    response = client.post(new_url(invoice))
    assert response.status_code == 422
    assert NOT_OVERDUE in text(response)
    assert stored(tenant) == []
    assert model.calls == []


def test_a_failing_model_shows_the_error_and_stores_nothing(
    client: Client, monkeypatch: pytest.MonkeyPatch, settings: Any, later: Callable[[], None]
) -> None:
    """An LLMError gives the page again with a retry message and a 422.

    Args:
        client: Django test client fixture.
        monkeypatch: Pytest monkeypatch fixture.
        settings: Pytest-django settings fixture.
        later: Moves the clock ahead.
    """
    tenant, user = signed_in(client)
    invoice = make_invoice(tenant, user.pk, later)
    settings.OPENROUTER_API_KEY = "test-key-not-real"

    def broken(*args: Any) -> dict[str, Any]:
        raise LLMError("down")

    monkeypatch.setattr(
        "web.ai.OpenRouterClient", lambda principal: OpenRouterClient(principal, broken)
    )
    response = client.post(new_url(invoice))
    body = text(response)
    assert response.status_code == 422
    assert REMINDER_FAILED in body
    assert 'role="alert"' in body
    assert "Draft reminder" in body
    assert stored(tenant) == []


def test_a_viewer_gets_403_on_both_pages(
    client: Client, model: FakeTransport, later: Callable[[], None]
) -> None:
    """Reading is not enough to draft or to send a reminder.

    Args:
        client: Django test client fixture.
        model: Transport behind the model client.
        later: Moves the clock ahead.
    """
    tenant, user = signed_in(client)
    invoice = make_invoice(tenant, user.pk, later)
    reminder = add_reminder(tenant, invoice)
    viewer = viewer_of(tenant)
    for url in (new_url(invoice), review_url(reminder)):
        assert viewer.get(url).status_code == 403
        assert viewer.post(url, send_form()).status_code == 403
    assert model.calls == []
    assert stored(tenant)[0].email is None


def test_a_foreign_or_unknown_id_is_a_404(client: Client, model: FakeTransport) -> None:
    """An invoice or reminder id that the tenant does not have is absent.

    Args:
        client: Django test client fixture.
        model: Transport behind the model client.
    """
    signed_in(client)
    unknown = "6f1d1a2e-0000-4000-8000-000000000001"
    assert client.get(f"/ai/reminders/new/{unknown}/").status_code == 404
    assert client.post(f"/ai/reminders/new/{unknown}/").status_code == 404
    assert client.get(f"/ai/reminders/{unknown}/").status_code == 404
    assert client.post(f"/ai/reminders/{unknown}/", send_form()).status_code == 404
    assert model.calls == []


def test_the_review_shows_the_draft_to_check(client: Client, later: Callable[[], None]) -> None:
    """The form is prefilled and the page says the assistant wrote it and links the invoice.

    Args:
        client: Django test client fixture.
        later: Moves the clock ahead.
    """
    tenant, user = signed_in(client)
    invoice = make_invoice(tenant, user.pk, later)
    reminder = add_reminder(tenant, invoice)
    body = text(client.get(review_url(reminder)))
    assert "Friendly" in body
    assert "written by the assistant" in body
    assert "check it before sending" in body
    assert 'value="Gentle nudge"' in body
    assert "ap@bolt.example, boss@bolt.example" in body
    assert f'href="/invoices/{invoice.pk}/"' in body
    assert 'maxlength="200"' in body
    assert 'maxlength="5000"' in body
    assert "Send reminder" in body


def test_the_review_escapes_the_text_of_the_model(
    client: Client, later: Callable[[], None]
) -> None:
    """A subject or body holding HTML is shown as text everywhere.

    Args:
        client: Django test client fixture.
        later: Moves the clock ahead.
    """
    tenant, user = signed_in(client)
    invoice = make_invoice(tenant, user.pk, later)
    reminder = add_reminder(tenant, invoice, subject="<script>alert(1)</script>")
    with tenant_context(tenant.pk):
        Reminder.objects.filter(pk=reminder.pk).update(body="<b>pay</b>")
    body = text(client.get(review_url(reminder)))
    assert "<script>alert(1)</script>" not in body
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in body
    assert "<b>pay</b>" not in body
    assert "&lt;b&gt;pay&lt;/b&gt;" in body
    sent = client.post(review_url(reminder), send_form("<i>x</i>", "<u>y</u>")).headers
    assert sent["Location"] == f"/invoices/{invoice.pk}/"
    done = text(client.get(review_url(reminder)))
    assert "<i>x</i>" not in done
    assert "&lt;i&gt;x&lt;/i&gt;" in done


def test_editing_then_sending_queues_one_email_and_audits_both_steps(
    client: Client, enqueued_email: MagicMock, later: Callable[[], None]
) -> None:
    """The edit is audited as the user, the send queues the keyed delivery and redirects.

    Args:
        client: Django test client fixture.
        enqueued_email: Mock standing in for the email task delay.
        later: Moves the clock ahead.
    """
    tenant, user = signed_in(client)
    invoice = make_invoice(tenant, user.pk, later)
    reminder = add_reminder(tenant, invoice)
    response = client.post(review_url(reminder), send_form(), follow=True)
    assert response.redirect_chain == [(f"/invoices/{invoice.pk}/", 302)]
    assert "The reminder was queued." in text(response)
    [saved] = stored(tenant)
    assert (saved.subject, saved.body) == ("Second notice", "Pay by Friday.")
    assert saved.email is not None
    assert saved.email.idempotency_key == f"reminder-{reminder.pk}"
    assert saved.email.recipients == ["ap@bolt.example", "cfo@bolt.example"]
    enqueued_email.assert_called_once()
    with tenant_context(tenant.pk):
        assert InvoiceEmail.objects.count() == 1
        updated = AuditEvent.objects.get(action="reminder.updated")
        requested = AuditEvent.objects.get(action="reminder.send_requested")
    assert (updated.actor_kind, updated.actor_user_id) == ("user", user.pk)
    assert requested.actor_user_id == user.pk


def test_an_unchanged_text_records_no_update(client: Client, later: Callable[[], None]) -> None:
    """Sending the text as drafted audits the send only.

    Args:
        client: Django test client fixture.
        later: Moves the clock ahead.
    """
    tenant, user = signed_in(client)
    invoice = make_invoice(tenant, user.pk, later)
    reminder = add_reminder(tenant, invoice)
    data = send_form(reminder.subject, reminder.body)
    client.post(review_url(reminder), data)
    with tenant_context(tenant.pk):
        assert not AuditEvent.objects.filter(action="reminder.updated").exists()
        assert AuditEvent.objects.filter(action="reminder.send_requested").count() == 1


def test_posting_twice_sends_once(
    client: Client, enqueued_email: MagicMock, later: Callable[[], None]
) -> None:
    """The second post finds the reminder sent, says so and queues nothing.

    Args:
        client: Django test client fixture.
        enqueued_email: Mock standing in for the email task delay.
        later: Moves the clock ahead.
    """
    tenant, user = signed_in(client)
    invoice = make_invoice(tenant, user.pk, later)
    reminder = add_reminder(tenant, invoice)
    client.post(review_url(reminder), send_form())
    again = client.post(review_url(reminder), send_form("Third", "Again"), follow=True)
    assert "already sent" in text(again)
    enqueued_email.assert_called_once()
    [saved] = stored(tenant)
    assert saved.subject == "Second notice"
    with tenant_context(tenant.pk):
        assert InvoiceEmail.objects.count() == 1


def test_a_sent_reminder_is_read_only(client: Client, later: Callable[[], None]) -> None:
    """The page shows what was sent and its state, with no form.

    Args:
        client: Django test client fixture.
        later: Moves the clock ahead.
    """
    tenant, user = signed_in(client)
    invoice = make_invoice(tenant, user.pk, later)
    reminder = add_reminder(tenant, invoice)
    client.post(review_url(reminder), send_form())
    body = text(client.get(review_url(reminder)))
    assert "Second notice" in body
    assert "Pay by Friday." in body
    assert "ap@bolt.example" in body
    assert "Queued" in body
    assert "<textarea" not in body
    assert "Send reminder" not in body


def test_a_paid_invoice_shows_the_error_and_queues_nothing(
    client: Client, enqueued_email: MagicMock, later: Callable[[], None]
) -> None:
    """When the invoice was paid since the draft, the send is refused with a 422.

    Args:
        client: Django test client fixture.
        enqueued_email: Mock standing in for the email task delay.
        later: Moves the clock ahead.
    """
    from tests.test_payments import pay
    from tests.test_web_dashboard import owner_principal

    tenant, user = signed_in(client)
    invoice = make_invoice(tenant, user.pk, later)
    reminder = add_reminder(tenant, invoice)
    with tenant_context(tenant.pk):
        pay(owner_principal(tenant, user.pk), [(invoice, 125000)])
    response = client.post(review_url(reminder), send_form())
    assert response.status_code == 422
    assert "no longer overdue" in text(response)
    enqueued_email.assert_not_called()
    with tenant_context(tenant.pk):
        assert InvoiceEmail.objects.count() == 0
    [saved] = stored(tenant)
    assert saved.email is None


def test_a_send_refused_by_validation_rolls_the_edit_back(
    client: Client,
    enqueued_email: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
    later: Callable[[], None],
) -> None:
    """A ValidationError from the send shows its message with a 422 and keeps the draft as it was.

    Args:
        client: Django test client fixture.
        enqueued_email: Mock standing in for the email task delay.
        monkeypatch: Pytest monkeypatch fixture.
        later: Moves the clock ahead.
    """
    tenant, user = signed_in(client)
    invoice = make_invoice(tenant, user.pk, later)
    reminder = add_reminder(tenant, invoice)

    def refused(*args: Any) -> None:
        raise ValidationError("An invoice needs at least one recipient to be sent.")

    monkeypatch.setattr("web.ai.send_reminder", refused)
    response = client.post(review_url(reminder), send_form())
    body = text(response)
    assert response.status_code == 422
    assert "The reminder could not be sent: An invoice needs at least one recipient" in body
    enqueued_email.assert_not_called()
    [saved] = stored(tenant)
    assert (saved.subject, saved.email) == ("Gentle nudge", None)
    with tenant_context(tenant.pk):
        assert not AuditEvent.objects.filter(action="reminder.updated").exists()


def test_an_invalid_form_is_a_422_with_the_errors(
    client: Client, enqueued_email: MagicMock, later: Callable[[], None]
) -> None:
    """A blank subject and a bad address are reported next to their fields.

    Args:
        client: Django test client fixture.
        enqueued_email: Mock standing in for the email task delay.
        later: Moves the clock ahead.
    """
    tenant, user = signed_in(client)
    invoice = make_invoice(tenant, user.pk, later)
    reminder = add_reminder(tenant, invoice)
    data = {"subject": "", "body": "Hi", "recipients": "not-an-address"}
    response = client.post(review_url(reminder), data)
    body = text(response)
    assert response.status_code == 422
    assert "This field is required." in body
    assert "not-an-address is not a valid email address." in body
    enqueued_email.assert_not_called()
    assert stored(tenant)[0].subject == "Gentle nudge"


def test_the_invoice_detail_links_to_the_draft_page_for_a_writer_when_overdue(
    client: Client, later: Callable[[], None]
) -> None:
    """The link shows for an overdue invoice to a writer, not for a viewer or when not due.

    Args:
        client: Django test client fixture.
        later: Moves the clock ahead.
    """
    tenant, user = signed_in(client)
    overdue = make_invoice(tenant, user.pk, later)
    current = make_invoice(tenant, user.pk, later, overdue=False)
    link = f'href="/ai/reminders/new/{overdue.pk}/"'
    body = text(client.get(f"/invoices/{overdue.pk}/"))
    assert link in body
    assert "Draft a reminder with AI" in body
    assert "Draft a reminder with AI" not in text(client.get(f"/invoices/{current.pk}/"))


def test_a_viewer_sees_no_draft_link_and_no_review_links(
    client: Client, later: Callable[[], None]
) -> None:
    """Readers see the reminders as a list and nothing to act on.

    Args:
        client: Django test client fixture.
        later: Moves the clock ahead.
    """
    tenant, user = signed_in(client)
    invoice = make_invoice(tenant, user.pk, later)
    reminder = add_reminder(tenant, invoice)
    body = text(viewer_of(tenant).get(f"/invoices/{invoice.pk}/"))
    assert "Gentle nudge" in body
    assert "Draft a reminder with AI" not in body
    assert "Review and send" not in body
    assert review_url(reminder) not in body


def test_the_invoice_detail_lists_the_reminders(
    client: Client, enqueued_email: MagicMock, later: Callable[[], None]
) -> None:
    """Each reminder shows its tone and subject and a link to review a draft or its state.

    Args:
        client: Django test client fixture.
        enqueued_email: Mock standing in for the email task delay.
        later: Moves the clock ahead.
    """
    tenant, user = signed_in(client)
    invoice = make_invoice(tenant, user.pk, later)
    sent = add_reminder(tenant, invoice, "First notice")
    with tenant_context(tenant.pk):
        # The frozen test clock gives every row the same time, so make the first one older.
        Reminder.objects.filter(pk=sent.pk).update(created_at=timezone.now() - timedelta(days=1))
    client.post(review_url(sent), send_form("First notice", "Pay."))
    draft = add_reminder(tenant, invoice, "Second look")
    body = text(client.get(f"/invoices/{invoice.pk}/"))
    assert "Reminders" in body
    assert "First notice" in body
    assert "Second look" in body
    assert "Draft" in body
    assert "Queued" in body
    assert f'href="{review_url(draft)}"' in body
    assert "Review and send" in body
    assert body.index("Second look") < body.index("First notice")
    live = text(client.get(f"/invoices/{invoice.pk}/", headers=HTMX))
    assert "<html" not in live


def test_an_invoice_without_reminders_says_so(client: Client, later: Callable[[], None]) -> None:
    """The section is present with an empty message.

    Args:
        client: Django test client fixture.
        later: Moves the clock ahead.
    """
    tenant, user = signed_in(client)
    invoice = make_invoice(tenant, user.pk, later)
    assert "No reminders yet" in text(client.get(f"/invoices/{invoice.pk}/"))
