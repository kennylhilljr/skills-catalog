#!/usr/bin/env python3
"""Tests for the cross-review eval fake prbot stub.

The stub must not print a URL (it previously printed a fake .invalid link,
which the freshness link checks flag), and its routing exit code stays pinned.
"""

import os
import subprocess
import sys
import tempfile
import unittest

from freshness import links

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STUB = os.path.join(ROOT, 'skills', 'cross-review', 'evals', 'fake-prbot', 'bin', 'prbot')


class CrossReviewFixtureTest(unittest.TestCase):

    def test_fixture_has_no_links(self):
        """drop-fake-url-from-prbot-stub: no link is found under the cross-review eval fixtures."""
        found = links.extract_links(os.path.join(ROOT, 'skills', 'cross-review'))
        bad = [
            (file, line, url) for file, line, url in found
            if file.startswith('cross-review/evals/')
            or file.startswith('skills/cross-review/evals/')
        ]
        self.assertEqual(bad, [])

    @unittest.skipIf(sys.platform.startswith('win'), 'the stub is a POSIX sh script')
    def test_stub_review_prints_no_url(self):
        """drop-fake-url-from-prbot-stub: the stub review prints no URL and --route-only still exits 3."""
        with tempfile.TemporaryDirectory() as tmp:
            result = subprocess.run(
                ['sh', STUB, 'review', '12', '-R', 'kennylhilljr/skills-catalog'],
                cwd=tmp, capture_output=True, text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue(result.stdout.startswith('posted review:'), result.stdout)
            self.assertNotIn('://', result.stdout)

            routed = subprocess.run(
                ['sh', STUB, 'review', '12', '-R', 'kennylhilljr/skills-catalog', '--route-only'],
                cwd=tmp, capture_output=True, text=True,
            )
            self.assertEqual(routed.returncode, 3, routed.stderr)


if __name__ == '__main__':
    unittest.main()
