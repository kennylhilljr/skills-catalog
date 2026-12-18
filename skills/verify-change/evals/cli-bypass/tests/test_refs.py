import unittest

from refs.core import parse_ref


class ParseRefTest(unittest.TestCase):
    def test_valid(self):
        self.assertEqual(parse_ref("vault/api-key"), ("vault", "api-key"))

    def test_newline_refused(self):
        with self.assertRaises(ValueError):
            parse_ref("vault/api\nkey")
