"""A function with type checking switched off."""

from typing import no_type_check


@no_type_check
def total(values: list[int]) -> int:
    """Return the sum."""
    return sum(values) + "1"
