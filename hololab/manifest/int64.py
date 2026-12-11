"""Exact integer parameter values shared by preparation and the pack worker."""

import re

_DECIMAL = re.compile(r"-?(?:0|[1-9][0-9]*)")


def parse_int64(name: str, value: object) -> int:
    if isinstance(value, str) and len(value) <= 20 and _DECIMAL.fullmatch(value):
        parsed = int(value)
        if abs(parsed) >= 1 << 53:
            value = parsed
    if type(value) is not int or not -(1 << 63) <= value < (1 << 63):
        raise ValueError(f"parameter {name!r}: expected a signed int64 integer")
    return value
