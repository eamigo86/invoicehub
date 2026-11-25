"""Template filter that formats money kept as integer cents."""

from django import template

register = template.Library()


@register.filter
def money(cents: int, currency: str = "USD") -> str:
    """Format an amount in cents as a decimal amount followed by its currency code.

    The split is done with integer arithmetic so that no amount ever passes through a float.

    Args:
        cents: Amount in cents, negative for a credit.
        currency: Currency code; a blank value means USD.

    Returns:
        Text such as 1,234.56 USD.
    """
    sign = "-" if cents < 0 else ""
    units, rest = divmod(abs(cents), 100)
    return f"{sign}{units:,}.{rest:02d} {currency or 'USD'}"
