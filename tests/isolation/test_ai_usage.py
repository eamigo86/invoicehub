"""The AI usage figures of one tenant never include, or show, another tenant's calls."""

import pytest
from django.test import Client

from accounts.models import User
from assistant.models import LLMCall
from assistant.services import usage_by_use_case
from tenancy.context import tenant_context
from tenancy.models import Membership, Tenant
from tests.conftest import active_without_transaction
from tests.test_assistant_usage import USAGE_URL, record
from tests.test_payments import make_tenant

pytestmark = pytest.mark.isolation

A_COST, B_COST = 1_111_111, 9_999_999


@pytest.fixture
def tenants() -> tuple[Tenant, Tenant]:
    """Create tenants A and B, each with one invoice draft call of a telling cost.

    Returns:
        Tenants A and B.
    """
    a, b = make_tenant(), make_tenant()
    for tenant, cost in [(a, A_COST), (b, B_COST)]:
        with tenant_context(tenant.pk):
            record(LLMCall.UseCase.DRAFT, 100, LLMCall.Outcome.OK, cost)
    return a, b


@pytest.mark.django_db
def test_the_usage_of_each_tenant_counts_only_its_own_calls(
    tenants: tuple[Tenant, Tenant],
) -> None:
    """Under A the figures are A's call alone, and under B they are B's.

    Args:
        tenants: Tenants A and B.
    """
    for tenant, cost in zip(tenants, [A_COST, B_COST], strict=True):
        with active_without_transaction(tenant.pk):
            [usage] = usage_by_use_case()
            assert (usage.calls, usage.cost_micros) == (1, cost)


def log_in(client: Client, member_of: Tenant, session_tenant: Tenant | None) -> None:
    """Log in as an owner of one tenant with a given session tenant.

    Args:
        client: Django test client.
        member_of: Tenant the user owns.
        session_tenant: Tenant to put in the session, or None for none.
    """
    user = User.objects.create_superuser("root", "root@example.com", "pw")
    Membership.objects.create(user=user, tenant=member_of, role=Membership.Role.OWNER)
    client.force_login(user)
    if session_tenant is not None:
        session = client.session
        session["tenant_id"] = str(session_tenant.pk)
        session.save()


@pytest.mark.django_db(transaction=True)
def test_the_usage_page_of_a_never_shows_the_figures_of_b(
    client: Client, tenants: tuple[Tenant, Tenant]
) -> None:
    """A's page shows A's cost and not B's.

    Args:
        client: Django test client fixture.
        tenants: Tenants A and B.
    """
    a, _ = tenants
    log_in(client, a, a)
    body = client.get(USAGE_URL).content.decode()
    assert "1.111111 USD" in body
    assert "9.999999 USD" not in body


@pytest.mark.django_db(transaction=True)
def test_the_usage_page_refuses_a_forged_or_missing_session_tenant(
    client: Client, tenants: tuple[Tenant, Tenant]
) -> None:
    """A member of A naming B in the session, or naming no tenant, gets 403 and no figures.

    Args:
        client: Django test client fixture.
        tenants: Tenants A and B.
    """
    a, b = tenants
    log_in(client, a, b)
    forged = client.get(USAGE_URL)
    assert forged.status_code == 403
    assert "9.999999 USD" not in forged.content.decode()
    assert client.get(USAGE_URL).status_code == 403
