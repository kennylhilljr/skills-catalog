"""Tests for tools/commit_trailer.py (FRS-12, FRS-24, BMP-1, BMP-3)."""

import importlib.util
import os
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_spec = importlib.util.spec_from_file_location('commit_trailer_under_test',
                                               os.path.join(REPO, 'tools', 'commit_trailer.py'))
helper = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(helper)

TRAILER = 'Co-authored-by: Kenny <29928292+kennylhilljr@users.noreply.github.com>'


class WithTrailerTests(unittest.TestCase):
    def test_title_only(self):
        self.assertEqual(helper.with_trailer('title'), 'title\n\n' + TRAILER)

    def test_title_and_body(self):
        self.assertEqual(helper.with_trailer('title\n\nbody one\nbody two'),
                         'title\n\nbody one\nbody two\n\n' + TRAILER)

    def test_trailing_newlines(self):
        self.assertEqual(helper.with_trailer('title\n\nbody\n\n\n'), 'title\n\nbody\n\n' + TRAILER)

    def test_existing_trailer_is_not_doubled(self):
        for message in ('title\n\n' + TRAILER, 'title\n\n' + TRAILER + '\n', 'title\n' + TRAILER,
                        'title\n\n' + TRAILER + '\n\n' + TRAILER):
            once = helper.with_trailer(message)
            self.assertEqual(once, 'title\n\n' + TRAILER, repr(message))
            self.assertEqual(helper.with_trailer(once), once)

    def test_first_line_never_changes(self):
        for message in ('title', 'title  ', 'title\nbody', 'title (FRS-12)\n\n' + TRAILER + '\n'):
            self.assertEqual(helper.with_trailer(message).split('\n')[0], message.split('\n')[0])


if __name__ == '__main__':
    unittest.main()
