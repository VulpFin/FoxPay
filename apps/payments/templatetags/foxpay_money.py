from decimal import Decimal, InvalidOperation

from django import template


register = template.Library()
ZERO_DECIMAL = {"BIF", "CLP", "DJF", "GNF", "JPY", "KMF", "KRW", "MGA", "PYG", "RWF", "UGX", "VND", "VUV", "XAF", "XOF", "XPF"}
THREE_DECIMAL = {"BHD", "JOD", "KWD", "OMR", "TND"}


# Only symbols that mean one currency to our sellers and buyers. Everything else,
# such as CAD or CNY, is shown by its code so "$" and "¥" are never ambiguous.
SYMBOLS = {"USD": "$", "EUR": "€", "GBP": "£", "JPY": "¥"}


def currency_places(currency):
    currency = str(currency).upper()
    return 0 if currency in ZERO_DECIMAL else 3 if currency in THREE_DECIMAL else 2


def parse_major_units(value, currency):
    """Turn what a person typed, such as "3.00", into minor units.

    Raises ValueError rather than rounding when the input has more decimals than
    the currency does.
    """
    value = str(value).strip()
    if len(value) > 20 or not value.isascii():
        raise ValueError("Enter a valid amount.")
    try:
        amount = Decimal(value)
    except InvalidOperation as exc:
        raise ValueError("Enter a valid amount.") from exc
    if not amount.is_finite() or amount <= 0 or amount >= 10 ** 12:
        raise ValueError("Enter a valid amount.")
    minor = amount.scaleb(currency_places(currency))
    if minor != minor.to_integral_value():
        raise ValueError("That amount has too many decimal places for this currency.")
    return int(minor)


@register.filter
def major_units(amount, currency="USD"):
    """Plain decimal for an input value, such as 3.00, with no symbol or commas."""
    places = currency_places(currency)
    return f"{Decimal(amount).scaleb(-places):.{places}f}"


@register.filter
def amount_step(currency):
    """Smallest amount that can be typed for a currency, such as 0.01."""
    return major_units(1, currency)


@register.filter
def money(amount, currency="USD"):
    if amount is None:
        return "-"
    currency = str(currency).upper()
    if currency == "USD" and 0 < amount < 100:
        return f"{amount}¢"
    places = currency_places(currency)
    value = f"{Decimal(amount).scaleb(-places):,.{places}f}"
    symbol = SYMBOLS.get(currency)
    return f"{symbol}{value}" if symbol else f"{currency} {value}".strip()
