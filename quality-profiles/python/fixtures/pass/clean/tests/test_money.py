import pytest

from app.money import split_minor


def test_shares_sum_to_the_total() -> None:
    assert split_minor(100, 3) == [34, 33, 33]


def test_zero_parts_is_refused() -> None:
    with pytest.raises(ValueError, match="positive"):
        split_minor(100, 0)
