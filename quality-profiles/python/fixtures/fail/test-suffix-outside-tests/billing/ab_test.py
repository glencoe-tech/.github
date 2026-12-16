"""Production A/B code whose file name ends in _test: the test-only relaxations do not reach it."""


def pick_VARIANT(user_id: int) -> str:
    """Pick the variant a user sees."""
    from zlib import crc32

    return "b" if crc32(str(user_id).encode()) % 2 else "a"
