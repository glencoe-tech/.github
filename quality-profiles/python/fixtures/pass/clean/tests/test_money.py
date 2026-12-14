from app.money import split_minor


def test_shares_sum_to_the_total() -> None:
    assert split_minor(100, 3) == [34, 33, 33]


def test_zero_parts_is_refused() -> None:
    refused = False
    try:
        split_minor(100, 0)
    except ValueError:
        refused = True
    assert refused
