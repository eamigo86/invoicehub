"""The money template filter formats integer cents with a currency code."""

import pytest

from web.templatetags.money import money


@pytest.mark.parametrize(
    ("cents", "currency", "expected"),
    [
        (0, "USD", "0.00 USD"),
        (5, "USD", "0.05 USD"),
        (123456, "CAD", "1,234.56 CAD"),
        (100000000, "MXN", "1,000,000.00 MXN"),
        (-250, "USD", "-2.50 USD"),
        (1999, "", "19.99 USD"),
    ],
)
def test_money_formats_cents_with_the_currency_code(
    cents: int, currency: str, expected: str
) -> None:
    """Cents become a grouped decimal amount, a blank currency means USD.

    Args:
        cents: Amount in cents.
        currency: Currency code.
        expected: Expected text.
    """
    assert money(cents, currency) == expected


def test_money_defaults_to_usd_and_never_goes_through_floats() -> None:
    """A huge amount keeps every digit, which a float could not."""
    assert money(9007199254740993) == "90,071,992,547,409.93 USD"
