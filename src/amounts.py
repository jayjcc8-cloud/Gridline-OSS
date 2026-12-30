"""Exact totals for settlement, forecast and decision curves."""

from decimal import Context, Decimal, ROUND_HALF_UP, Rounded, localcontext
import re

_SUM_CONTEXT = Context(prec=28)
_SUM_CONTEXT.traps[Rounded] = True


def input_mwh(value):
    if not isinstance(value, str) or not re.fullmatch(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)", value):
        raise ValueError("电量应为有限十进制数字")
    return format(Decimal(value), "f")


def display_mwh(value):
    """Round a final report cell to three decimals. Missing cells stay empty in CSV."""
    if value is None:
        return None
    with localcontext() as ctx:
        ctx.rounding = ROUND_HALF_UP
        text = format(Decimal(value), ".3f")
    return "0.000" if text == "-0.000" else text


def exact_difference(left, right):
    if left is None or right is None:
        return None
    try:
        result = _SUM_CONTEXT.subtract(left, right)
        return result.copy_abs() if result.is_zero() else result
    except Rounded:
        return Decimal(exact_sum((left, right.copy_negate())))


def scaled_magnitude(value, multiplier):
    """Multiply a magnitude by a small integer without rounding a threshold comparison."""
    magnitude = value.copy_abs()
    try:
        return _SUM_CONTEXT.multiply(magnitude, multiplier)
    except Rounded:
        with localcontext(_SUM_CONTEXT) as ctx:
            ctx.prec = len(magnitude.as_tuple().digits) + len(str(multiplier))
            return ctx.multiply(magnitude, multiplier)


def descending_magnitude(value):
    """Largest absolute error first, preserving digits beyond the current decimal precision."""
    return Decimal(value or 0).copy_abs().copy_negate()


def exact_sum(values):
    """Keep the scale of the source amounts, including for mixed-precision inputs."""
    values = [v if isinstance(v, Decimal) else Decimal(v) for v in values if v is not None]
    if not values:
        return None
    with localcontext(_SUM_CONTEXT) as ctx:
        try:
            return format(sum(values), "f")
        except Rounded:
            # Ordinary meter readings fit directly. Wider or mixed-scale values
            # need enough digits for every integer and fractional place plus carries.
            ctx.prec = max(28, max(v.adjusted() for v in values)
                           - min(v.as_tuple().exponent for v in values) + len(str(len(values))) + 2)
            return format(sum(values), "f")
