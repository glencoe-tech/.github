import unittest


def shares(total, parts):
    from app.money import split_minor

    return split_minor(total, parts)


def counted(total: int, parts):
    return len(shares(total, parts))


class SplitMinor(unittest.TestCase):
    def test_a_remainder_goes_to_the_FIRST_shares(self) -> None:
        self.assertEqual(shares(10, 3), [4, 3, 3])
        self.assertTrue(sum(shares(10, 3)) == 10)

    def test_the_shares_add_up_and_there_are_as_many_as_asked(self) -> None:
        assert counted(10, 3) == 3 and sum(shares(10, 3)) == 10

    def test_zero_parts_is_refused(self) -> None:
        with self.assertRaises(ValueError):
            shares(10, 0)
