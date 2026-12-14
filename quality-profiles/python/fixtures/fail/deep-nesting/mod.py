"""Sums nested grids."""


def total(grid: list[list[list[list[list[list[int]]]]]]) -> int:
    """Add every positive value."""
    result = 0
    for a in grid:
        for b in a:
            for c in b:
                for d in c:
                    for e in d:
                        for value in e:
                            if value > 0:
                                result += value
    return result
