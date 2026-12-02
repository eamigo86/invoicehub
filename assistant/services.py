"""Business logic of the assistant app: the monthly AI budget and the usage per use case."""

from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

from django.conf import settings
from django.db.models import Aggregate, Count, F, Q, Sum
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


class _Percentile(Aggregate):
    """PostgreSQL percentile_disc: the first value at or above a fraction of the ordered rows.

    The result is a value that was observed, never an interpolation, so integer columns stay
    integers.
    """

    function = "PERCENTILE_DISC"
    template = "%(function)s(%(fraction)s) WITHIN GROUP (ORDER BY %(expressions)s)"


@dataclass(frozen=True)
class UseCaseUsage:
    """What the model calls of one use case consumed in a month.

    Attributes:
        use_case: The feature the calls served.
        calls: Number of calls, retries included.
        cost_micros: Total cost in millionths of a dollar.
        p50_ms: Median latency in milliseconds.
        p95_ms: 95th percentile latency in milliseconds.
        errors: Calls that failed or gave no answer.
        invalid: Answers that did not match the schema and were retried.
    """

    use_case: LLMCall.UseCase
    calls: int
    cost_micros: int
    p50_ms: int
    p95_ms: int
    errors: int
    invalid: int


def usage_by_use_case(month: date | None = None) -> list[UseCaseUsage]:
    """Sum the active tenant's model calls of one UTC month per use case.

    Errors and invalid answers are counted apart: an invalid answer is retried and may still
    end in a usable one, while an error leaves the feature without an answer. With no active
    tenant it fails closed: require_current_tenant_id raises TenantNotSet.

    Args:
        month: Any day of the UTC month to sum; the current month when omitted.

    Returns:
        One entry per use case that made calls in the month, costliest first.
    """
    tenant_id = require_current_tenant_id()
    start = _month_start() if month is None else datetime(month.year, month.month, 1, tzinfo=UTC)
    end = (start.replace(day=28) + timedelta(days=4)).replace(day=1)
    rows = (
        LLMCall.objects.filter(tenant_id=tenant_id, created_at__gte=start, created_at__lt=end)
        .values("use_case")
        .annotate(
            calls=Count("pk"),
            cost_micros=Sum("cost_micros"),
            p50_ms=_Percentile("latency_ms", fraction=0.5),
            p95_ms=_Percentile("latency_ms", fraction=0.95),
            errors=Count("pk", filter=Q(outcome=LLMCall.Outcome.ERROR)),
            invalid=Count("pk", filter=Q(outcome=LLMCall.Outcome.INVALID)),
        )
        .order_by("-cost_micros", "use_case")
    )
    return [UseCaseUsage(**{**row, "use_case": LLMCall.UseCase(row["use_case"])}) for row in rows]
