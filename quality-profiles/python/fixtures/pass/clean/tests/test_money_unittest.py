import unittest


def shares(total, parts):
    from app.money import split_minor

    return split_minor(total, parts)


class SplitMinor(unittest.TestCase):
    def test_a_remainder_goes_to_the_FIRST_shares(self) -> None:
        self.assertEqual(shares(10, 3), [4, 3, 3])
        self.assertTrue(sum(shares(10, 3)) == 10 and len(shares(10, 3)) == 3)

    def test_zero_parts_is_refused(self) -> None:
        with self.assertRaises(ValueError):
            shares(10, 0)
