"""Business logic of the assistant app: the monthly AI budget."""

from datetime import datetime

from django.conf import settings
from django.db.models import F, Sum
from django.utils import timezone

from assistant.models import LLMCall, MonthlySpend
from tenancy.context import require_current_tenant_id


def _month_start() -> datetime:
    """Return the first instant of the current UTC month.

    Returns:
        A timezone-aware datetime at the start of the month.
    """
    return timezone.now().replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def budget_spent() -> bool:
    """Tell whether this month's AI budget is spent for the active tenant.

    The budget is spent when the tenant's own spend or the platform total of this UTC month
    has reached its cap. It opens no transaction, so it works inside any. With no active
    tenant it fails closed: require_current_tenant_id raises TenantNotSet.

    Returns:
        True when model calls must be refused.
    """
    tenant_id = require_current_tenant_id()
    start = _month_start()
    spent = LLMCall.objects.filter(tenant_id=tenant_id, created_at__gte=start).aggregate(
        total=Sum("cost_micros")
    )["total"]
    if (spent or 0) >= settings.LLM_TENANT_MONTHLY_BUDGET_MICROS:
        return True
    platform = MonthlySpend.objects.filter(month=start.date()).first()
    return (platform.cost_micros if platform else 0) >= settings.LLM_GLOBAL_MONTHLY_BUDGET_MICROS


def add_to_global_spend(cost_micros: int) -> None:
    """Add a cost to the platform total of the current UTC month.

    Args:
        cost_micros: Cost in millionths of a dollar.
    """
    # ponytail: the single counter row per month is a hot row; per-tenant counters if
    # contention matters.
    row, _ = MonthlySpend.objects.get_or_create(month=_month_start().date())
    MonthlySpend.objects.filter(pk=row.pk).update(cost_micros=F("cost_micros") + cost_micros)
