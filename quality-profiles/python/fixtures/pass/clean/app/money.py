"""Split amounts of minor units exactly."""


def split_minor(total_minor: int, parts: int) -> list[int]:
    """Split `total_minor` into `parts` shares that sum to it, larger shares first."""
    if parts <= 0:
        raise ValueError("parts must be positive")
    if total_minor < 0:
        raise ValueError("total_minor must not be negative")
    share, remainder = divmod(total_minor, parts)
    return [share + 1 if index < remainder else share for index in range(parts)]
