"""Template filter that formats money kept as integer cents."""

from django import template

from billing.pdf import format_basis_points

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


@register.filter
def percent(basis_points: int) -> str:
    """Format a rate kept in basis points as a percentage.

    Args:
        basis_points: Rate in basis points, where 825 means 8.25 percent.

    Returns:
        The rate such as 8.25%.
    """
    return format_basis_points(basis_points)
