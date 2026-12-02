"""The monthly AI budget: per tenant and for the whole platform."""

from datetime import timedelta
from typing import Any

import pytest
from django.utils import timezone

from assistant.llm import BudgetExceeded, LLMError, OpenRouterClient
from assistant.models import LLMCall, MonthlySpend
from assistant.services import budget_spent
from tenancy.context import TenantNotSet, current_tenant_id
from tenancy.models import Tenant
from tenancy.permissions import Principal
from tests.test_assistant_llm import MODEL, FakeTransport, Total, reply, usage_reply

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def api_key(settings: Any) -> None:
    """Give the client an obviously fake key and generous default caps.

    Args:
        settings: pytest-django settings fixture.
    """
    settings.OPENROUTER_API_KEY = "test-key-not-real"
    settings.LLM_TENANT_MONTHLY_BUDGET_MICROS = 1000
    settings.LLM_GLOBAL_MONTHLY_BUDGET_MICROS = 5000


@pytest.fixture
def tenant(untransacted_tenant: Tenant) -> Tenant:
    """Use the tenant that is active outside an atomic block, which the model client requires.

    Args:
        untransacted_tenant: Tenant made active without an atomic block of its own.

    Returns:
        The tenant.
    """
    return untransacted_tenant


@pytest.fixture
def principal(tenant: Tenant) -> Principal:
    """Build a principal with no permissions.

    Args:
        tenant: Active tenant.

    Returns:
        The principal.
    """
    return Principal(tenant.pk, frozenset())


def spend(tenant: Tenant, micros: int) -> LLMCall:
    """Record a call of the tenant that cost the given amount.

    Args:
        tenant: Tenant that made the call.
        micros: Cost in millionths of a dollar.

    Returns:
        The saved call.
    """
    call: LLMCall = LLMCall.objects.create(
        tenant_id=tenant.pk, model=MODEL, latency_ms=1, outcome="ok", cost_micros=micros
    )
    return call


def month_start() -> Any:
    """Return the first instant of the current UTC month.

    Returns:
        A timezone-aware datetime.
    """
    return timezone.now().replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def ask(principal: Principal, transport: FakeTransport) -> Total:
    """Make one structured call.

    Args:
        principal: Principal the client acts for.
        transport: Transport that records the request.

    Returns:
        The parsed answer.
    """
    return OpenRouterClient(principal, transport).complete_structured(
        [], Total, model=MODEL, use_case=LLMCall.UseCase.DRAFT
    )


def test_a_call_is_refused_without_a_request_once_the_tenant_cap_is_reached(
    principal: Principal, tenant: Tenant
) -> None:
    """The tenant spend of this month reaching its cap stops the call before it is sent.

    Args:
        principal: Principal the client acts for.
        tenant: Active tenant.
    """
    spend(tenant, 1000)
    transport = FakeTransport(reply(content='{"total_cents": 1}'))
    with pytest.raises(BudgetExceeded):
        ask(principal, transport)
    assert transport.calls == []
    assert LLMCall.objects.count() == 1


def test_a_call_is_refused_once_the_global_cap_is_reached(principal: Principal) -> None:
    """The platform total reaching the global cap stops the call, whoever spent it.

    Args:
        principal: Principal the client acts for.
    """
    MonthlySpend.objects.create(month=month_start().date(), cost_micros=5000)
    transport = FakeTransport(reply(content='{"total_cents": 1}'))
    with pytest.raises(BudgetExceeded):
        ask(principal, transport)
    assert transport.calls == []


def test_a_call_just_below_both_caps_is_allowed(principal: Principal, tenant: Tenant) -> None:
    """One micro below each cap still lets the call through.

    Args:
        principal: Principal the client acts for.
        tenant: Active tenant.
    """
    spend(tenant, 999)
    MonthlySpend.objects.create(month=month_start().date(), cost_micros=4999)
    transport = FakeTransport(reply(content='{"total_cents": 1}'))
    assert ask(principal, transport) == Total(total_cents=1)
    assert len(transport.calls) == 1


def test_spend_of_the_previous_month_does_not_count(principal: Principal, tenant: Tenant) -> None:
    """A tenant over the cap last month starts this month with a clean slate.

    Args:
        principal: Principal the client acts for.
        tenant: Active tenant.
    """
    old = spend(tenant, 100_000)
    LLMCall.objects.filter(pk=old.pk).update(created_at=month_start() - timedelta(seconds=1))
    MonthlySpend.objects.create(
        month=(month_start() - timedelta(days=1)).date().replace(day=1), cost_micros=10**9
    )
    assert budget_spent() is False
    assert ask(principal, FakeTransport(reply(content='{"total_cents": 1}')))


def test_every_recorded_call_adds_its_cost_to_the_monthly_total(principal: Principal) -> None:
    """Each request, whatever its outcome, adds its cost to the one row of the month.

    Args:
        principal: Principal the client acts for.
    """
    transport = FakeTransport(
        usage_reply("nope", cost="0.0001"), usage_reply('{"total_cents": 1}', cost="0.0002")
    )
    ask(principal, transport)
    assert MonthlySpend.objects.get().cost_micros == 300
    assert MonthlySpend.objects.get().month == month_start().date()


def test_budget_exceeded_is_an_llm_error() -> None:
    """Callers that handle LLMError also handle a refused call."""
    assert issubclass(BudgetExceeded, LLMError)


def test_budget_spent_needs_an_active_tenant() -> None:
    """Without an active tenant the check fails closed."""
    token = current_tenant_id.set(None)
    try:
        with pytest.raises(TenantNotSet):
            budget_spent()
    finally:
        current_tenant_id.reset(token)
