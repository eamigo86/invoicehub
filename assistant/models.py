"""Models of the assistant app."""

from django.db import models

from core.models import Currency
from tenancy.models import TenantModel


class LLMCall(TenantModel):
    """One request to the model provider, with what it consumed and how it went.

    A row is written for every HTTP request, so a retry after an invalid answer has its own
    row. Cost is an integer in millionths of the currency unit, because the provider reports
    sub-cent amounts: 1 cent is 10,000 micros.

    Attributes:
        model: The model that served the call, as the provider reported it.
        prompt_tokens: Tokens of the request.
        completion_tokens: Tokens of the answer.
        cost_micros: Cost in millionths of the currency unit.
        currency: Currency of the cost.
        latency_ms: Duration of the request in milliseconds.
        outcome: Whether the answer was usable, did not match the schema, or the call failed.
        use_case: The feature that made the call; unknown for calls recorded before use cases
            were.
        created_at: When the call was recorded.
    """

    class Outcome(models.TextChoices):
        """How a call ended."""

        OK = "ok"
        INVALID = "invalid"
        ERROR = "error"

    class UseCase(models.TextChoices):
        """The feature a call served."""

        UNKNOWN = "unknown", "Unknown"
        DRAFT = "invoice_draft", "Invoice draft"
        QUESTION = "question", "Business question"
        EXPLANATION = "match_explanation", "Match explanation"
        REMINDER = "reminder", "Dunning reminder"
        SUGGESTION = "line_suggestion", "Line suggestion"
        EVAL = "eval", "Eval run"

    model = models.CharField(max_length=200)
    prompt_tokens = models.PositiveIntegerField(default=0)
    completion_tokens = models.PositiveIntegerField(default=0)
    cost_micros = models.PositiveBigIntegerField(default=0)
    currency = models.CharField(max_length=3, choices=Currency, default=Currency.USD)
    latency_ms = models.PositiveIntegerField()
    outcome = models.CharField(max_length=10, choices=Outcome)
    use_case = models.CharField(max_length=20, choices=UseCase, default=UseCase.UNKNOWN)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        """Model options."""

        ordering = ["-created_at", "-id"]

    def __str__(self) -> str:
        """Describe the call by model and outcome.

        Returns:
            A label such as anthropic/claude-haiku-5.5 ok.
        """
        return f"{self.model} {self.outcome}"


class MonthlySpend(models.Model):
    """The platform-wide AI spend of one UTC month.

    The row holds only the total of all tenants, with no tenant id or any tenant data. That is
    why it needs no Row-Level Security, and it lets the global cap be checked without any
    database role that bypasses Row-Level Security.

    Attributes:
        month: First day of the UTC month.
        cost_micros: Total cost of the month in millionths of a dollar.
    """

    month = models.DateField(unique=True)
    cost_micros = models.PositiveBigIntegerField(default=0)

    def __str__(self) -> str:
        """Describe the row by month and total.

        Returns:
            A label such as 2026-11-01 1250.
        """
        return f"{self.month} {self.cost_micros}"
