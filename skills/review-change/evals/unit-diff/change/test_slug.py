import unittest

from src.slug import slugify


class SlugifyTest(unittest.TestCase):
    def test_lowercases_and_joins_spaces(self):
        self.assertEqual(slugify("Hello  World"), "hello-world")
