"""The AI budget never lets one tenant see or consume another tenant's spend."""

from typing import Any

import pytest
from django.utils import timezone

from assistant.models import LLMCall, MonthlySpend
from assistant.services import add_to_global_spend, budget_spent
from tenancy.context import TenantNotSet, current_tenant_id
from tenancy.models import Tenant
from tests.conftest import active_without_transaction
from tests.test_assistant_llm import MODEL
from tests.test_payments import make_tenant

pytestmark = [pytest.mark.isolation, pytest.mark.django_db]


@pytest.fixture(autouse=True)
def caps(settings: Any) -> None:
    """Set small caps so a few micros reach them.

    Args:
        settings: pytest-django settings fixture.
    """
    settings.LLM_TENANT_MONTHLY_BUDGET_MICROS = 1000
    settings.LLM_GLOBAL_MONTHLY_BUDGET_MICROS = 5000


@pytest.fixture
def tenants() -> tuple[Tenant, Tenant]:
    """Create two tenants with complete issuer details.

    Returns:
        Tenants A and B.
    """
    return make_tenant(), make_tenant()


def spend(tenant: Tenant, micros: int) -> None:
    """Record a call of the tenant, which must be the active one.

    Args:
        tenant: Tenant that made the call.
        micros: Cost in millionths of a dollar.
    """
    LLMCall.objects.create(
        tenant_id=tenant.pk, model=MODEL, latency_ms=1, outcome="ok", cost_micros=micros
    )


def test_a_at_its_cap_does_not_make_the_budget_of_b_spent(
    tenants: tuple[Tenant, Tenant],
) -> None:
    """Tenant A reaching its cap leaves B free to call the model.

    Args:
        tenants: Tenants A and B.
    """
    a, b = tenants
    with active_without_transaction(a.pk):
        spend(a, 1000)
        assert budget_spent() is True
    with active_without_transaction(b.pk):
        assert budget_spent() is False


def test_the_rows_of_b_never_count_toward_the_spend_of_a(
    tenants: tuple[Tenant, Tenant],
) -> None:
    """Under A only A's rows are summed, even when B spent far more this month.

    Args:
        tenants: Tenants A and B.
    """
    a, b = tenants
    with active_without_transaction(b.pk):
        spend(b, 10**6)
    with active_without_transaction(a.pk):
        spend(a, 1)
        assert budget_spent() is False


def test_the_monthly_total_has_no_field_that_points_at_a_tenant() -> None:
    """The counter holds only a month and an amount, so it carries no tenant data."""
    names = {field.name for field in MonthlySpend._meta.get_fields()}
    assert names == {"id", "month", "cost_micros"}


def test_the_global_total_sums_every_tenant_and_reveals_only_a_boolean(
    tenants: tuple[Tenant, Tenant],
) -> None:
    """Calls of both tenants add up to the platform total, which a tenant sees as spent or not.

    Args:
        tenants: Tenants A and B.
    """
    a, b = tenants
    with active_without_transaction(a.pk):
        add_to_global_spend(3000)
        assert budget_spent() is False
    with active_without_transaction(b.pk):
        add_to_global_spend(3000)
        assert budget_spent() is True
    month = timezone.now().replace(day=1).date()
    assert MonthlySpend.objects.get(month=month).cost_micros == 6000
    with active_without_transaction(a.pk):
        assert budget_spent() is True


def test_budget_spent_without_a_tenant_fails_closed() -> None:
    """No active tenant means no answer, never a platform-wide one."""
    token = current_tenant_id.set(None)
    try:
        with pytest.raises(TenantNotSet):
            budget_spent()
    finally:
        current_tenant_id.reset(token)
