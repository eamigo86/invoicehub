"""AI usage per use case: the monthly aggregates and the admin page that shows them."""

from datetime import timedelta

import pytest
from django.test import Client
from django.urls import reverse

from accounts.models import User
from assistant.models import LLMCall
from assistant.services import UseCaseUsage, usage_by_use_case
from tenancy.context import TenantNotSet, current_tenant_id, tenant_context
from tenancy.models import Membership, Tenant
from tests.test_assistant_budget import month_start
from tests.test_assistant_llm import MODEL
from tests.test_payments import make_tenant

OK, ERROR, INVALID = LLMCall.Outcome.OK, LLMCall.Outcome.ERROR, LLMCall.Outcome.INVALID
DRAFT, QUESTION = LLMCall.UseCase.DRAFT, LLMCall.UseCase.QUESTION
USAGE_URL = "/admin/assistant/llmcall/usage/"


def record(
    use_case: LLMCall.UseCase, latency_ms: int, outcome: str = OK, cost_micros: int = 0
) -> LLMCall:
    """Save a call of the active tenant.

    Args:
        use_case: Feature the call served.
        latency_ms: Duration of the call.
        outcome: How the call ended.
        cost_micros: Cost in millionths of a dollar.

    Returns:
        The saved call.
    """
    call: LLMCall = LLMCall.objects.create(
        model=MODEL,
        use_case=use_case,
        latency_ms=latency_ms,
        outcome=outcome,
        cost_micros=cost_micros,
    )
    return call


def last_month(call: LLMCall) -> None:
    """Move a call to the last second of the previous UTC month.

    Args:
        call: Call to move.
    """
    LLMCall.objects.filter(pk=call.pk).update(created_at=month_start() - timedelta(seconds=1))


@pytest.mark.django_db
def test_the_months_calls_are_summed_per_use_case_costliest_first(tenant: Tenant) -> None:
    """Each use case gets its calls, cost, latency percentiles, errors and invalid answers.

    Args:
        tenant: Active tenant.
    """
    for latency, outcome, cost in [(100, OK, 10), (200, ERROR, 0), (300, INVALID, 30)]:
        record(DRAFT, latency, outcome, cost)
    record(DRAFT, 400, OK, 40)
    record(QUESTION, 50, OK, 500)
    assert usage_by_use_case() == [
        UseCaseUsage(QUESTION, calls=1, cost_micros=500, p50_ms=50, p95_ms=50, errors=0, invalid=0),
        UseCaseUsage(DRAFT, calls=4, cost_micros=80, p50_ms=200, p95_ms=400, errors=1, invalid=1),
    ]


@pytest.mark.django_db
def test_the_percentiles_are_latencies_that_were_observed(tenant: Tenant) -> None:
    """Over 10 to 200 ms the p50 is the 10th value and the p95 the 19th, with no interpolation.

    Args:
        tenant: Active tenant.
    """
    for latency in range(10, 201, 10):
        record(DRAFT, latency)
    [usage] = usage_by_use_case()
    assert (usage.p50_ms, usage.p95_ms) == (100, 190)


@pytest.mark.django_db
def test_only_the_chosen_utc_month_counts_and_the_current_one_is_the_default(
    tenant: Tenant,
) -> None:
    """A call of last month is left out now and is the only one when that month is asked for.

    Args:
        tenant: Active tenant.
    """
    last_month(record(DRAFT, 100, OK, 7))
    record(DRAFT, 100, OK, 5)
    assert [u.cost_micros for u in usage_by_use_case()] == [5]
    any_day_of_last_month = (month_start() - timedelta(days=1)).date()
    assert [u.cost_micros for u in usage_by_use_case(any_day_of_last_month)] == [7]


@pytest.mark.django_db
def test_no_calls_means_no_rows(tenant: Tenant) -> None:
    """A month without calls has nothing to show.

    Args:
        tenant: Active tenant.
    """
    assert usage_by_use_case() == []


@pytest.mark.django_db
def test_without_a_tenant_the_usage_fails_closed() -> None:
    """No active tenant means no answer, never a platform-wide one."""
    token = current_tenant_id.set(None)
    try:
        with pytest.raises(TenantNotSet):
            usage_by_use_case()
    finally:
        current_tenant_id.reset(token)


@pytest.fixture
def owner(client: Client) -> Tenant:
    """Log in as an owner of a new tenant and make it the session tenant.

    Args:
        client: Django test client fixture.

    Returns:
        The tenant.
    """
    tenant = make_tenant()
    user = User.objects.create_superuser("root", "root@example.com", "pw")
    Membership.objects.create(user=user, tenant=tenant, role=Membership.Role.OWNER)
    client.force_login(user)
    session = client.session
    session["tenant_id"] = str(tenant.pk)
    session.save()
    return tenant


@pytest.mark.django_db(transaction=True)
def test_the_usage_page_shows_each_use_case_with_cost_percentiles_and_rates(
    client: Client, owner: Tenant
) -> None:
    """Costs read in dollars to the micro, and errors and invalid answers as shares of calls.

    Args:
        client: Logged in test client.
        owner: Session tenant.
    """
    with tenant_context(owner.pk):
        record(DRAFT, 120, OK, 1_234_567)
        record(DRAFT, 80, ERROR)
        record(DRAFT, 100, INVALID)
        record(DRAFT, 90, OK)
    response = client.get(reverse("admin:assistant_llmcall_usage"))
    assert response.status_code == 200
    body = response.content.decode()
    for text in ["Invoice draft", "1.234567 USD", "90 ms", "120 ms", "25.0%"]:
        assert text in body
    assert "Business question" not in body


@pytest.mark.django_db(transaction=True)
def test_the_usage_page_shows_the_month_asked_for_or_else_the_current_one(
    client: Client, owner: Tenant
) -> None:
    """A month query picks that UTC month; a malformed one falls back to the current month.

    Args:
        client: Logged in test client.
        owner: Session tenant.
    """
    with tenant_context(owner.pk):
        last_month(record(QUESTION, 100, OK, 7_000_000))
        record(DRAFT, 100, OK, 5_000_000)
    previous = (month_start() - timedelta(days=1)).strftime("%Y-%m")
    body = client.get(USAGE_URL, {"month": previous}).content.decode()
    assert "7.000000 USD" in body
    assert "5.000000 USD" not in body
    for month in ["", "2026-13", "nonsense"]:
        body = client.get(USAGE_URL, {"month": month}).content.decode()
        assert "5.000000 USD" in body
        assert "7.000000 USD" not in body


@pytest.mark.django_db(transaction=True)
def test_the_call_list_links_to_the_usage_page_and_is_read_only(
    client: Client, owner: Tenant
) -> None:
    """The changelist offers the usage page and no way to add a call.

    Args:
        client: Logged in test client.
        owner: Session tenant.
    """
    body = client.get(reverse("admin:assistant_llmcall_changelist")).content.decode()
    assert USAGE_URL in body
    assert client.get(reverse("admin:assistant_llmcall_add")).status_code == 403
