"""The API token pages of the tenant UI: list, issue with a one-time plaintext, and revoke."""

import re
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from django.core.exceptions import ValidationError
from django.test import Client
from django.urls import reverse
from django.utils.dateformat import format as format_date

from tenancy.context import tenant_context
from tenancy.models import ApiToken, Membership, Tenant
from tenancy.permissions import Permission, Principal
from tenancy.tokens import authenticate_token, hash_token, issue_token
from tests.test_tenant_selection import join, make_user, text
from tests.test_web_customers import viewer_signed_in
from tests.test_web_dashboard import signed_in

pytestmark = pytest.mark.django_db(transaction=True)

READ = Permission.INVOICES_READ.value
WRITE = Permission.INVOICES_WRITE.value


def make_token(tenant: Tenant, name: str = "ci", scopes: list[str] | None = None) -> ApiToken:
    """Issue a token in a tenant through the service.

    Args:
        tenant: Tenant that owns the token.
        name: Token name.
        scopes: Scopes to grant, read by default.

    Returns:
        The stored token.
    """
    with tenant_context(tenant.pk):
        token, _ = issue_token(Principal(tenant.pk, frozenset(Permission)), name, scopes or [READ])
    return token


def stored(tenant: Tenant) -> list[ApiToken]:
    """List the stored tokens of a tenant.

    Args:
        tenant: Tenant to read.

    Returns:
        The tokens, oldest first.
    """
    return list(ApiToken.objects.filter(tenant=tenant).order_by("pk"))


def test_the_urls_sit_under_settings() -> None:
    """The three token routes have stable names and paths."""
    assert reverse("web:tokens") == "/settings/tokens/"
    assert reverse("web:token_new") == "/settings/tokens/new/"
    assert reverse("web:token_revoke", args=[7]) == "/settings/tokens/7/revoke/"


def test_the_settings_navigation_links_tokens_for_managers_only(client: Client) -> None:
    """An owner sees the API tokens tab, and a viewer does not.

    Args:
        client: Django test client fixture.
    """
    signed_in(client)
    assert 'href="/settings/tokens/"' in text(client.get("/settings/"))
    other = Client()
    viewer_signed_in(other)
    assert 'href="/settings/tokens/"' not in text(other.get("/settings/"))


def test_the_list_shows_the_columns_in_the_tenant_timezone(client: Client) -> None:
    """Name, scopes, creator and times are shown, the times in the timezone of the tenant.

    Args:
        client: Django test client fixture.
    """
    tenant, user = signed_in(client)
    tenant.timezone = "Asia/Tokyo"
    tenant.save()
    with tenant_context(tenant.pk):
        principal = Principal(tenant.pk, frozenset(Permission), user_id=user.pk)
        token, _ = issue_token(principal, "ci", [READ, WRITE], created_by=user)
    ApiToken.objects.filter(pk=token.pk).update(created_at=datetime(2026, 3, 1, 20, 30, tzinfo=UTC))
    body = text(client.get("/settings/tokens/"))
    assert "ci" in body
    assert "invoices:read" in body and "invoices:write" in body
    assert user.email in body
    token.refresh_from_db()
    local = token.created_at.astimezone(ZoneInfo("Asia/Tokyo"))
    assert format_date(local, "M j, Y H:i T") in body
    assert "Mar 2, 2026 05:30 JST" in body
    assert f"/settings/tokens/{token.pk}/revoke/" in body
    assert "Active" in body


def test_a_revoked_token_is_marked_and_has_no_revoke_button(client: Client) -> None:
    """A revoked token shows when it was revoked and cannot be revoked again.

    Args:
        client: Django test client fixture.
    """
    tenant, _ = signed_in(client)
    token = make_token(tenant)
    client.post(f"/settings/tokens/{token.pk}/revoke/")
    body = text(client.get("/settings/tokens/"))
    assert "Revoked" in body
    assert f"/settings/tokens/{token.pk}/revoke/" not in body


def test_a_token_without_a_creator_is_listed(client: Client) -> None:
    """A token whose creator was deleted shows a dash instead of a name.

    Args:
        client: Django test client fixture.
    """
    tenant, _ = signed_in(client)
    make_token(tenant)
    assert "\u2014" in text(client.get("/settings/tokens/"))


def test_an_empty_list_says_so(client: Client) -> None:
    """Without tokens the page explains it.

    Args:
        client: Django test client fixture.
    """
    signed_in(client)
    assert "No API tokens yet" in text(client.get("/settings/tokens/"))


def test_the_new_form_offers_exactly_the_token_scopes(client: Client) -> None:
    """The scopes are checkboxes of the token scopes, and there is no introspection or value field.

    Args:
        client: Django test client fixture.
    """
    signed_in(client)
    body = text(client.get("/settings/tokens/new/"))
    for scope in ("invoices:read", "invoices:write", "reconciliation:write"):
        assert f'value="{scope}"' in body
    assert "tokens:manage" not in body
    assert "introspection" not in body
    assert 'name="plaintext"' not in body


def test_issuing_shows_the_plaintext_once_and_stores_only_its_hash(client: Client) -> None:
    """The response to the post carries the token, uncached; the database holds only the hash.

    Args:
        client: Django test client fixture.
    """
    tenant, user = signed_in(client)
    response = client.post("/settings/tokens/new/", {"name": "ci", "scopes": [READ, WRITE]})
    assert response.status_code == 200
    assert "no-store" in response.headers["Cache-Control"]
    body = text(response)
    (token,) = stored(tenant)
    assert (token.name, token.scopes, token.created_by_id) == ("ci", [READ, WRITE], user.pk)
    match = re.search(r'id="token-value"[^>]*value="(ih_[^"]+)"', body)
    assert match
    plaintext = match.group(1)
    assert token.token_hash == hash_token(plaintext)
    assert authenticate_token(plaintext) == token
    assert "will not be shown again" in body
    assert "Copy" in body
    again = text(client.get("/settings/tokens/"))
    assert plaintext not in again
    assert plaintext not in text(client.get("/settings/tokens/new/"))


def test_a_posted_introspection_flag_or_plaintext_is_ignored(client: Client) -> None:
    """Posting allow_introspection and a chosen value stores a plain token with a random value.

    Args:
        client: Django test client fixture.
    """
    tenant, _ = signed_in(client)
    chosen = "ih_chosen-by-the-attacker"
    data = {
        "name": "ci",
        "scopes": [READ],
        "allow_introspection": "on",
        "plaintext": chosen,
    }
    response = client.post("/settings/tokens/new/", data)
    assert response.status_code == 200
    (token,) = stored(tenant)
    assert token.allow_introspection is False
    assert token.token_hash != hash_token(chosen)
    assert chosen not in text(response)
    assert authenticate_token(chosen) is None


@pytest.mark.parametrize(
    "data",
    [
        {"name": "", "scopes": [READ]},
        {"name": "ci", "scopes": []},
        {"name": "ci", "scopes": ["tokens:manage"]},
        {"name": "ci", "scopes": ["settings:manage"]},
    ],
)
def test_a_bad_form_is_refused_and_issues_nothing(client: Client, data: dict[str, Any]) -> None:
    """A blank name, no scope or a scope that is not a token scope is a 422.

    Args:
        client: Django test client fixture.
        data: Posted form data.
    """
    tenant, _ = signed_in(client)
    response = client.post("/settings/tokens/new/", data)
    assert response.status_code == 422
    assert stored(tenant) == []


def test_a_service_refusal_is_shown_on_the_form(
    client: Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A validation error raised by the service is shown, and no plaintext page is rendered.

    Args:
        client: Django test client fixture.
        monkeypatch: Pytest monkeypatch fixture.
    """
    signed_in(client)

    def refuse(*args: Any, **kwargs: Any) -> None:
        raise ValidationError("Refused by the service.")

    monkeypatch.setattr("web.tokens.issue_token", refuse)
    response = client.post("/settings/tokens/new/", {"name": "ci", "scopes": [READ]})
    assert response.status_code == 422
    assert "Refused by the service." in text(response)


def test_revoking_stamps_the_token_and_it_stops_authenticating(client: Client) -> None:
    """The revoke post redirects with a message and the token no longer authenticates.

    Args:
        client: Django test client fixture.
    """
    tenant, _ = signed_in(client)
    with tenant_context(tenant.pk):
        token, raw = issue_token(Principal(tenant.pk, frozenset(Permission)), "ci", [READ])
    response = client.post(f"/settings/tokens/{token.pk}/revoke/", follow=True)
    assert response.redirect_chain == [("/settings/tokens/", 302)]
    assert "ci was revoked." in text(response)
    assert stored(tenant)[0].revoked_at is not None
    assert authenticate_token(raw) is None


def test_revoking_is_post_only(client: Client) -> None:
    """A GET to the revoke URL is refused and revokes nothing.

    Args:
        client: Django test client fixture.
    """
    tenant, _ = signed_in(client)
    token = make_token(tenant)
    assert client.get(f"/settings/tokens/{token.pk}/revoke/").status_code == 405
    assert stored(tenant)[0].revoked_at is None


def test_the_token_of_another_company_is_a_404(client: Client) -> None:
    """Revoking an id that belongs to another tenant is a 404 and changes nothing.

    Args:
        client: Django test client fixture.
    """
    signed_in(client)
    other = join(make_user("zed"), "Other Co", Membership.Role.OWNER)
    foreign = make_token(other)
    assert client.post(f"/settings/tokens/{foreign.pk}/revoke/").status_code == 404
    assert stored(other)[0].revoked_at is None


@pytest.mark.parametrize("role", [Membership.Role.VIEWER, Membership.Role.ACCOUNTANT])
def test_a_role_without_tokens_manage_gets_403_everywhere(client: Client, role: str) -> None:
    """Viewers and accountants can neither see the tokens nor change them.

    Args:
        client: Django test client fixture.
        role: Role without tokens:manage.
    """
    user = make_user("rob")
    tenant = join(user, "Role Co", Membership.Role(role))
    client.force_login(user)
    client.post(f"/tenants/{tenant.pk}/select/")
    token = make_token(tenant)
    assert client.get("/settings/tokens/").status_code == 403
    assert client.get("/settings/tokens/new/").status_code == 403
    assert client.post("/settings/tokens/new/", {"name": "x", "scopes": [READ]}).status_code == 403
    assert client.post(f"/settings/tokens/{token.pk}/revoke/").status_code == 403
    assert len(stored(tenant)) == 1
    assert stored(tenant)[0].revoked_at is None
