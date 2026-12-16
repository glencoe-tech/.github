"""Production code whose file name starts with test_: the test-only relaxations do not reach it."""


def is_TEST_mode(flag: str) -> bool:
    """Report whether a flag selects test mode."""
    from os import environ

    return environ.get(flag) == "1"
