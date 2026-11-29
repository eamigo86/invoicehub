"""The company settings pages of the tenant UI: issuer details, tax rates and invoice series."""

from typing import Any
from zoneinfo import ZoneInfo

import pytest
from django.core.exceptions import ValidationError
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from billing.models import Customer, Invoice, InvoiceLine, InvoiceLineTax, InvoiceSeries, TaxRate
from tenancy.context import tenant_context
from tenancy.models import Membership, Tenant
from tenancy.permissions import Permission, Principal
from tests.test_payments import issued_invoice
from tests.test_tenant_selection import join, make_user, text
from tests.test_web_customers import viewer_signed_in
from tests.test_web_dashboard import signed_in
from web.company import SERIES, TAX_RATES

pytestmark = pytest.mark.django_db(transaction=True)

ISSUER = {
    "legal_name": "Acme Holdings LLC",
    "ein": "12-3456789",
    "address_line1": "9 Elm St",
    "address_line2": "Suite 4",
    "city": "Dallas",
    "state": "TX",
    "postal_code": "75001",
    "country": "US",
    "default_currency": "CAD",
    "timezone": "America/Chicago",
}


def accountant_signed_in(client: Client) -> Tenant:
    """Sign in an accountant, who writes invoices but may not manage settings.

    Args:
        client: Test client to sign in.

    Returns:
        The tenant.
    """
    user = make_user("amy")
    tenant = join(user, "Books Co", Membership.Role.ACCOUNTANT)
    client.force_login(user)
    client.post(f"/tenants/{tenant.pk}/select/")
    return tenant


def make_rate(tenant: Tenant, name: str = "Austin", rate_bp: int = 825) -> TaxRate:
    """Create a tax rate in a tenant.

    Args:
        tenant: Tenant that owns the rate.
        name: Rate name.
        rate_bp: Rate in basis points.

    Returns:
        The tax rate.
    """
    with tenant_context(tenant.pk):
        rate: TaxRate = TaxRate.objects.create(name=name, rate_bp=rate_bp)
    return rate


def use_rate(tenant: Tenant, rate: TaxRate) -> None:
    """Put a tax rate on an invoice line, which protects it against deletion.

    Args:
        tenant: Tenant that owns the rate.
        rate: Tax rate to use.
    """
    with tenant_context(tenant.pk):
        invoice = Invoice.objects.create(
            customer=Customer.objects.create(name="Client"), currency="USD"
        )
        line = InvoiceLine.objects.create(
            invoice=invoice, position=1, description="x", quantity=1, unit_price=100
        )
        InvoiceLineTax.objects.create(
            line=line, name=rate.name, rate_bp=rate.rate_bp, amount=8, tax_rate=rate
        )


def make_series(tenant: Tenant, kind: str = Invoice.Kind.INVOICE, prefix: str = "INV-") -> Any:
    """Create an invoice series in a tenant.

    Args:
        tenant: Tenant that owns the series.
        kind: Kind of document it numbers.
        prefix: Prefix of the references.

    Returns:
        The series.
    """
    with tenant_context(tenant.pk):
        return InvoiceSeries.objects.create(kind=kind, prefix=prefix, year=2026, next_number=7)


def stored_issuer(tenant: Tenant) -> dict[str, Any]:
    """Read the stored issuer fields and the name of a tenant.

    Args:
        tenant: Tenant to reload.

    Returns:
        The issuer values, plus the name.
    """
    row = Tenant.objects.get(pk=tenant.pk)
    return {**{field: getattr(row, field) for field in ISSUER}, "name": row.name}


def test_the_urls_sit_under_settings() -> None:
    """The settings routes have stable names and paths."""
    assert reverse("web:settings") == "/settings/"
    assert reverse("web:tax_rates") == "/settings/tax-rates/"
    assert reverse("web:tax_rate_new") == "/settings/tax-rates/new/"
    assert reverse("web:tax_rate_edit", args=[7]) == "/settings/tax-rates/7/edit/"
    assert reverse("web:tax_rate_delete", args=[7]) == "/settings/tax-rates/7/delete/"
    assert reverse("web:series_list") == "/settings/series/"
    assert reverse("web:series_new") == "/settings/series/new/"
    assert reverse("web:series_edit", args=[7]) == "/settings/series/7/edit/"
    assert reverse("web:series_delete", args=[7]) == "/settings/series/7/delete/"


def test_the_navigation_links_settings_and_marks_it_current(client: Client) -> None:
    """Every page of the layout links to the settings, marked current on the settings pages.

    Args:
        client: Django test client fixture.
    """
    signed_in(client)
    assert 'href="/settings/"' in text(client.get("/"))
    body = text(client.get("/settings/series/"))
    assert 'href="/settings/" aria-current="page"' in body


def test_a_viewer_is_offered_the_settings_to_read(client: Client) -> None:
    """A read-only member sees the link, since the settings pages can be read.

    Args:
        client: Django test client fixture.
    """
    viewer_signed_in(client)
    assert 'href="/settings/"' in text(client.get("/"))


def test_anonymous_visitors_are_sent_to_the_login(client: Client) -> None:
    """The settings pages need a signed-in user.

    Args:
        client: Django test client fixture.
    """
    assert client.get("/settings/").status_code == 302
    assert client.post("/settings/tax-rates/new/", {}).status_code == 302


def test_the_issuer_form_shows_the_current_details(client: Client) -> None:
    """The settings page is the issuer form, filled with the stored details and a save button.

    Args:
        client: Django test client fixture.
    """
    signed_in(client)
    body = text(client.get("/settings/"))
    assert 'value="Acme Inc."' in body
    assert 'value="Austin"' in body
    assert 'name="default_currency"' in body
    assert 'name="timezone"' in body
    assert "Save" in body
    assert 'name="name"' not in body


def test_the_issuer_form_labels_read_well(client: Client) -> None:
    """The EIN, the address lines and the currencies show readable labels.

    Args:
        client: Django test client fixture.
    """
    signed_in(client)
    body = text(client.get("/settings/"))
    assert "EIN" in body
    assert "Address line 1" in body
    assert ">USD</option>" in body


def test_the_issuer_details_are_saved_through_the_service(client: Client) -> None:
    """A valid form stores every issuer field and goes back to the page with a message.

    Args:
        client: Django test client fixture.
    """
    tenant, _ = signed_in(client)
    response = client.post("/settings/", ISSUER, follow=True)
    assert response.redirect_chain == [("/settings/", 302)]
    assert "Company details were saved." in text(response)
    assert {k: v for k, v in stored_issuer(tenant).items() if k != "name"} == ISSUER


def test_an_invalid_issuer_form_is_refused_and_nothing_changes(client: Client) -> None:
    """A malformed EIN gives a 422 with the field error and keeps the stored details.

    Args:
        client: Django test client fixture.
    """
    tenant, _ = signed_in(client)
    before = stored_issuer(tenant)
    response = client.post("/settings/", {**ISSUER, "ein": "123"})
    assert response.status_code == 422
    assert "Enter an EIN as NN-NNNNNNN." in text(response)
    assert stored_issuer(tenant) == before


def test_a_posted_name_or_tenant_never_changes_the_tenant_row(client: Client) -> None:
    """Only the issuer fields are read, so a posted name, id or tenant is ignored.

    Args:
        client: Django test client fixture.
    """
    tenant, _ = signed_in(client)
    other = Tenant.objects.create(name="Other")
    data = {**ISSUER, "name": "Renamed", "id": str(other.pk), "tenant": str(other.pk)}
    assert client.post("/settings/", data).status_code == 302
    assert stored_issuer(tenant)["name"] == "Acme"
    assert Tenant.objects.get(pk=other.pk).legal_name == ""


def test_a_service_refusal_is_shown_on_the_form(
    client: Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A validation error raised by the service, such as after a race, is shown on its field.

    Args:
        client: Django test client fixture.
        monkeypatch: Pytest monkeypatch fixture.
    """
    signed_in(client)

    def refuse(principal: Any, tenant: Any) -> None:
        raise ValidationError({"city": ["The city is not served."]})

    monkeypatch.setattr("web.company.update_issuer", refuse)
    response = client.post("/settings/", ISSUER)
    assert response.status_code == 422
    assert "The city is not served." in text(response)


def test_a_viewer_reads_the_issuer_without_a_way_to_change_it(client: Client) -> None:
    """A read-only member sees the details in disabled fields and gets 403 on a save.

    Args:
        client: Django test client fixture.
    """
    tenant = viewer_signed_in(client)
    body = text(client.get("/settings/"))
    assert "disabled" in body
    assert "Save" not in body
    assert client.post("/settings/", ISSUER).status_code == 403
    assert stored_issuer(tenant)["legal_name"] == ""


def test_an_accountant_cannot_save_the_issuer(client: Client) -> None:
    """Writing invoices is not enough to change the company details.

    Args:
        client: Django test client fixture.
    """
    tenant = accountant_signed_in(client)
    assert client.get("/settings/").status_code == 200
    assert client.post("/settings/", ISSUER).status_code == 403
    assert stored_issuer(tenant)["legal_name"] == ""


def test_the_issuer_page_only_takes_get_and_post(client: Client) -> None:
    """Other methods are refused.

    Args:
        client: Django test client fixture.
    """
    signed_in(client)
    assert client.delete("/settings/").status_code == 405


def test_the_tax_rate_list_shows_percentages_and_controls(client: Client) -> None:
    """Each rate is listed in percent with edit and delete controls, and a link to create one.

    Args:
        client: Django test client fixture.
    """
    tenant, _ = signed_in(client)
    rate = make_rate(tenant)
    body = text(client.get("/settings/tax-rates/"))
    assert "Austin" in body
    assert "8.25%" in body
    assert f"/settings/tax-rates/{rate.pk}/edit/" in body
    assert f"/settings/tax-rates/{rate.pk}/delete/" in body
    assert "/settings/tax-rates/new/" in body


def test_an_empty_tax_rate_list_says_so(client: Client) -> None:
    """Without rates the page explains it.

    Args:
        client: Django test client fixture.
    """
    signed_in(client)
    assert "No tax rates yet" in text(client.get("/settings/tax-rates/"))


def test_a_tax_rate_is_created_from_a_percentage(client: Client) -> None:
    """Posting 8.25 stores 825 basis points under the active tenant and redirects to the list.

    Args:
        client: Django test client fixture.
    """
    tenant, _ = signed_in(client)
    response = client.post("/settings/tax-rates/new/", {"name": "Austin", "rate": "8.25"})
    assert response.status_code == 302
    assert response.headers["Location"] == "/settings/tax-rates/"
    with tenant_context(tenant.pk):
        assert [(r.name, r.rate_bp) for r in TaxRate.objects.all()] == [("Austin", 825)]
    assert "Austin was saved." in text(client.get("/settings/tax-rates/"))


@pytest.mark.parametrize("rate", ["100.01", "-1", "8.255", "abc", ""])
def test_a_bad_rate_is_refused(client: Client, rate: str) -> None:
    """A rate above 100, negative, with three decimals or not a number is a 422.

    Args:
        client: Django test client fixture.
        rate: Posted percentage.
    """
    tenant, _ = signed_in(client)
    response = client.post("/settings/tax-rates/new/", {"name": "Austin", "rate": rate})
    assert response.status_code == 422
    with tenant_context(tenant.pk):
        assert TaxRate.objects.count() == 0


def test_a_duplicate_tax_rate_name_is_a_field_error(client: Client) -> None:
    """A second rate with a name the tenant already uses is refused on the name field.

    Args:
        client: Django test client fixture.
    """
    tenant, _ = signed_in(client)
    make_rate(tenant)
    response = client.post("/settings/tax-rates/new/", {"name": "Austin", "rate": "1"})
    assert response.status_code == 422
    assert "A tax rate with this name already exists." in text(response)


def test_a_service_refusal_on_a_tax_rate_is_shown(
    client: Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A validation error raised by the service, such as a lost race, is shown on its field.

    Args:
        client: Django test client fixture.
        monkeypatch: Pytest monkeypatch fixture.
    """
    signed_in(client)

    def refuse(principal: Any, rate: Any) -> None:
        raise ValidationError({"name": ["Taken a moment ago."]})

    monkeypatch.setattr(TAX_RATES, "save", refuse)
    response = client.post("/settings/tax-rates/new/", {"name": "Austin", "rate": "1"})
    assert response.status_code == 422
    assert "Taken a moment ago." in text(response)


def test_a_tax_rate_is_edited_with_its_percentage_prefilled(client: Client) -> None:
    """The edit form shows 8.25 and a new value replaces the stored basis points.

    Args:
        client: Django test client fixture.
    """
    tenant, _ = signed_in(client)
    rate = make_rate(tenant)
    url = f"/settings/tax-rates/{rate.pk}/edit/"
    assert 'value="8.25"' in text(client.get(url))
    assert client.post(url, {"name": "Austin city", "rate": "9"}).status_code == 302
    with tenant_context(tenant.pk):
        stored = TaxRate.objects.get(pk=rate.pk)
        assert (stored.name, stored.rate_bp) == ("Austin city", 900)


def test_a_tax_rate_keeps_its_own_name_on_edit(client: Client) -> None:
    """Saving a rate without renaming it is not a duplicate of itself.

    Args:
        client: Django test client fixture.
    """
    tenant, _ = signed_in(client)
    rate = make_rate(tenant)
    response = client.post(f"/settings/tax-rates/{rate.pk}/edit/", {"name": "Austin", "rate": "1"})
    assert response.status_code == 302


def test_an_unused_tax_rate_is_deleted(client: Client) -> None:
    """Deleting a rate that no invoice uses removes it and says so.

    Args:
        client: Django test client fixture.
    """
    tenant, _ = signed_in(client)
    rate = make_rate(tenant)
    response = client.post(f"/settings/tax-rates/{rate.pk}/delete/", follow=True)
    assert response.redirect_chain == [("/settings/tax-rates/", 302)]
    assert "Austin was deleted." in text(response)
    with tenant_context(tenant.pk):
        assert TaxRate.objects.count() == 0


def test_a_used_tax_rate_is_kept_with_a_message(client: Client) -> None:
    """A rate on an invoice line is refused with a 409 and a message, and stays.

    Args:
        client: Django test client fixture.
    """
    tenant, _ = signed_in(client)
    rate = make_rate(tenant)
    use_rate(tenant, rate)
    response = client.post(f"/settings/tax-rates/{rate.pk}/delete/")
    assert response.status_code == 409
    assert "Austin is used on invoices and cannot be deleted." in text(response)
    with tenant_context(tenant.pk):
        assert TaxRate.objects.count() == 1


def test_tax_rate_deletion_is_post_only(client: Client) -> None:
    """A GET to the delete URL is refused and deletes nothing.

    Args:
        client: Django test client fixture.
    """
    tenant, _ = signed_in(client)
    rate = make_rate(tenant)
    assert client.get(f"/settings/tax-rates/{rate.pk}/delete/").status_code == 405
    with tenant_context(tenant.pk):
        assert TaxRate.objects.count() == 1


def test_a_viewer_reads_the_tax_rates_and_gets_403_on_every_write(client: Client) -> None:
    """A read-only member sees the rates without controls, and every write is refused.

    Args:
        client: Django test client fixture.
    """
    tenant = viewer_signed_in(client)
    rate = make_rate(tenant)
    body = text(client.get("/settings/tax-rates/"))
    assert "Austin" in body
    assert "/settings/tax-rates/new/" not in body
    assert f"/settings/tax-rates/{rate.pk}/edit/" not in body
    assert f"/settings/tax-rates/{rate.pk}/delete/" not in body
    assert client.get("/settings/tax-rates/new/").status_code == 403
    assert client.post("/settings/tax-rates/new/", {"name": "x", "rate": "1"}).status_code == 403
    assert client.get(f"/settings/tax-rates/{rate.pk}/edit/").status_code == 403
    assert client.post(f"/settings/tax-rates/{rate.pk}/delete/").status_code == 403
    with tenant_context(tenant.pk):
        assert [r.name for r in TaxRate.objects.all()] == ["Austin"]


def test_an_accountant_cannot_write_tax_rates(client: Client) -> None:
    """Writing invoices is not enough to manage tax rates.

    Args:
        client: Django test client fixture.
    """
    tenant = accountant_signed_in(client)
    rate = make_rate(tenant)
    assert client.get("/settings/tax-rates/").status_code == 200
    assert client.post(f"/settings/tax-rates/{rate.pk}/delete/").status_code == 403


def test_the_series_list_shows_the_counters_and_controls(client: Client) -> None:
    """Each series is listed with its kind, prefix, year and next number.

    Args:
        client: Django test client fixture.
    """
    tenant, _ = signed_in(client)
    series = make_series(tenant)
    body = text(client.get("/settings/series/"))
    for expected in ("INV-", "2026", ">7<", "Invoice"):
        assert expected in body
    assert f"/settings/series/{series.pk}/edit/" in body
    assert f"/settings/series/{series.pk}/delete/" in body
    assert "/settings/series/new/" in body


def test_an_empty_series_list_says_so(client: Client) -> None:
    """Without series the page explains that they appear with the first issued document.

    Args:
        client: Django test client fixture.
    """
    signed_in(client)
    assert "No series yet" in text(client.get("/settings/series/"))


def test_a_series_starts_at_one_in_the_current_year(client: Client) -> None:
    """Creating a series stores the counter the service sets, whatever the form says.

    Args:
        client: Django test client fixture.
    """
    tenant, _ = signed_in(client)
    data = {"kind": "credit_note", "prefix": "CN-", "year": "1999", "next_number": "50"}
    assert client.post("/settings/series/new/", data).status_code == 302
    with tenant_context(tenant.pk):
        stored = InvoiceSeries.objects.get()
    assert (stored.kind, stored.prefix, stored.next_number) == ("credit_note", "CN-", 1)
    assert stored.year == timezone.now().astimezone(ZoneInfo(tenant.timezone)).year


def test_a_second_series_of_a_kind_is_a_field_error(client: Client) -> None:
    """A tenant has one series per kind, so another of the same kind is refused.

    Args:
        client: Django test client fixture.
    """
    tenant, _ = signed_in(client)
    make_series(tenant)
    response = client.post("/settings/series/new/", {"kind": "invoice", "prefix": "X-"})
    assert response.status_code == 422
    assert "A series of this kind already exists." in text(response)


def test_a_service_refusal_on_a_series_is_shown(
    client: Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A validation error raised by the service, such as a lost race, is shown on the form.

    Args:
        client: Django test client fixture.
        monkeypatch: Pytest monkeypatch fixture.
    """
    signed_in(client)

    def refuse(principal: Any, series: Any) -> None:
        raise ValidationError({"prefix": ["Prefix refused."]})

    monkeypatch.setattr(SERIES, "save", refuse)
    response = client.post("/settings/series/new/", {"kind": "invoice", "prefix": "X-"})
    assert response.status_code == 422
    assert "Prefix refused." in text(response)


def test_only_the_prefix_of_a_series_can_be_edited(client: Client) -> None:
    """The kind is shown disabled, and a posted kind, year or counter never changes the row.

    Args:
        client: Django test client fixture.
    """
    tenant, _ = signed_in(client)
    series = make_series(tenant)
    url = f"/settings/series/{series.pk}/edit/"
    assert "disabled" in text(client.get(url))
    data = {"kind": "credit_note", "prefix": "FAC-", "year": "1999", "next_number": "1"}
    assert client.post(url, data).status_code == 302
    with tenant_context(tenant.pk):
        stored = InvoiceSeries.objects.get(pk=series.pk)
    assert (stored.kind, stored.prefix, stored.year, stored.next_number) == (
        "invoice",
        "FAC-",
        2026,
        7,
    )


def test_an_unused_series_is_deleted(client: Client) -> None:
    """Deleting a series that numbered nothing removes it and says so.

    Args:
        client: Django test client fixture.
    """
    tenant, _ = signed_in(client)
    series = make_series(tenant)
    response = client.post(f"/settings/series/{series.pk}/delete/", follow=True)
    assert response.redirect_chain == [("/settings/series/", 302)]
    assert "INV- (invoice) was deleted." in text(response)
    with tenant_context(tenant.pk):
        assert InvoiceSeries.objects.count() == 0


def test_a_series_with_issued_numbers_is_kept_with_a_message(client: Client) -> None:
    """A series that numbered an invoice is refused with a 409 and a message, and stays.

    Args:
        client: Django test client fixture.
    """
    tenant, user = signed_in(client)
    with tenant_context(tenant.pk):
        principal = Principal(tenant.pk, frozenset(Permission), user_id=user.pk)
        issued_invoice(principal, Customer.objects.create(name="Client"))
        series = InvoiceSeries.objects.get()
    response = client.post(f"/settings/series/{series.pk}/delete/")
    assert response.status_code == 409
    assert "has issued numbers and cannot be deleted." in text(response)
    with tenant_context(tenant.pk):
        assert InvoiceSeries.objects.count() == 1


def test_a_viewer_reads_the_series_and_gets_403_on_every_write(client: Client) -> None:
    """A read-only member sees the series without controls, and every write is refused.

    Args:
        client: Django test client fixture.
    """
    tenant = viewer_signed_in(client)
    series = make_series(tenant)
    body = text(client.get("/settings/series/"))
    assert "INV-" in body
    assert "/settings/series/new/" not in body
    assert f"/settings/series/{series.pk}/edit/" not in body
    assert f"/settings/series/{series.pk}/delete/" not in body
    assert client.get("/settings/series/new/").status_code == 403
    assert (
        client.post("/settings/series/new/", {"kind": "invoice", "prefix": "X"}).status_code == 403
    )
    assert client.get(f"/settings/series/{series.pk}/edit/").status_code == 403
    assert client.post(f"/settings/series/{series.pk}/delete/").status_code == 403
    with tenant_context(tenant.pk):
        assert [s.prefix for s in InvoiceSeries.objects.all()] == ["INV-"]
